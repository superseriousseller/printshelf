"""
PrintShelf API — 3D print tracking with multi-user authentication.

Endpoints in this file cover the v1 build order steps 1-2:
  - /api/health
  - /api/auth/register, /api/auth/login, /api/auth/me
  - /api/auth/api-key/regenerate

Layered features (printers, filaments, prints, import-url, uploads,
profiles, stats, stripe, community filaments) are added in subsequent
modules and routed from here.
"""
from dotenv import load_dotenv
load_dotenv()

import logging
import os
import sys
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import attribution
import rate_limiter
from events import track
from models import User, get_db, init_db
from auth import (
    create_user, authenticate_user, create_access_token,
    get_current_user, regenerate_api_key,
)
from routes import printers as printers_routes
from routes import filaments as filaments_routes
from routes import prints as prints_routes
from routes import profile as profile_routes
from routes import web_auth as web_auth_routes
from routes import web_dashboard as web_dashboard_routes
from routes import homepage as homepage_routes
from routes import uploads as uploads_routes
from routes import imports as imports_routes
from routes import admin as admin_routes
from routes import billing as billing_routes
from routes import cron as cron_routes
from routes import stats as stats_routes
from routes import tesla as tesla_routes

# --- Logging ---
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

APP_ENV = os.environ.get("APP_ENV", "development")
APP_DOMAIN = os.environ.get("APP_DOMAIN", "printshelf.app")
APP_URL = os.environ.get("APP_URL", "https://printshelf.app")
APP_VERSION = "0.1.0"

# --- Sentry (optional, gated on env + DSN) ---
SENTRY_DSN = os.environ.get("SENTRY_DSN")
if SENTRY_DSN and APP_ENV in ("production", "staging"):
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            environment=APP_ENV,
            traces_sample_rate=0.1,
            send_default_pii=False,
            max_breadcrumbs=50,
            integrations=[FastApiIntegration()],
        )
        logger.info("Sentry initialized")
    except Exception as e:
        logger.error(f"Sentry init failed: {e}")


# Hide interactive API docs + schema in deployed envs — /docs, /redoc and
# /openapi.json otherwise leak the full route map (incl. admin/auth/billing).
# Local dev (APP_ENV=development) keeps them.
_DOCS_PUBLIC = APP_ENV not in ("production", "staging")

app = FastAPI(
    title="PrintShelf API",
    description="3D print tracking for makers",
    version=APP_VERSION,
    docs_url="/docs" if _DOCS_PUBLIC else None,
    redoc_url="/redoc" if _DOCS_PUBLIC else None,
    openapi_url="/openapi.json" if _DOCS_PUBLIC else None,
)


# --- CORS ---
# Chrome extension origin (chrome-extension://<id>) must be in ALLOWED_ORIGINS.
_default_origins = "http://localhost:5173,http://localhost:3000"
_allowed_origins_raw = os.environ.get("ALLOWED_ORIGINS", _default_origins)
ALLOWED_ORIGINS = [o.strip() for o in _allowed_origins_raw.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Silent signup attribution (Referer/UTM/landing-path capture) ---
app.middleware("http")(attribution.capture_attribution_middleware)


# --- Baseline security response headers (every response) ---
@app.middleware("http")
async def security_headers_middleware(request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
    return response


@app.middleware("http")
async def _staging_noindex(request, call_next):
    """Staging must never be indexed (it served a sitemap with no noindex)."""
    response = await call_next(request)
    _u = os.environ.get("APP_URL", "")
    if "staging" in _u or "railway.app" in _u:
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


# Branded 404 for browsers (was raw JSON {"detail":"Not Found"}); API paths and
# non-HTML clients keep the JSON body (2026-12-03 audit).
from starlette.exceptions import HTTPException as _StarletteHTTPException
from fastapi.exception_handlers import http_exception_handler as _default_http_handler
from fastapi.templating import Jinja2Templates as _J2

_404_templates = _J2(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates"))


@app.exception_handler(_StarletteHTTPException)
async def _branded_404(request, exc):
    wants_html = "text/html" in (request.headers.get("accept") or "")
    if exc.status_code == 404 and wants_html and not request.url.path.startswith("/api/"):
        from auth import filament_preview_enabled as _fpe, instruments_index_enabled as _iie
        _404_templates.env.globals.setdefault("filament_preview_enabled", _fpe)
        _404_templates.env.globals.setdefault("instruments_index_enabled", _iie)
        return _404_templates.TemplateResponse(request, "404.html", {"current_user": None}, status_code=404)
    return await _default_http_handler(request, exc)


app.include_router(printers_routes.router)
app.include_router(filaments_routes.router)
app.include_router(prints_routes.router)
app.include_router(profile_routes.router)
app.include_router(homepage_routes.router)
app.include_router(uploads_routes.router)
app.include_router(imports_routes.router)
app.include_router(web_auth_routes.router)
app.include_router(web_dashboard_routes.router)
app.include_router(admin_routes.router)
app.include_router(billing_routes.router)
app.include_router(cron_routes.router)
app.include_router(stats_routes.router)
app.include_router(tesla_routes.router)

# Serve /static/* (CSS, future favicon etc.)
from fastapi.staticfiles import StaticFiles  # noqa: E402
import mimetypes  # noqa: E402
# StaticFiles guesses content types via mimetypes; .webmanifest isn't a default.
mimetypes.add_type("application/manifest+json", ".webmanifest")
_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
app.mount("/static", StaticFiles(directory=os.path.join(_BACKEND_DIR, "static")), name="static")

# Local uploads served when R2 isn't configured (dev mode).
# In production these requests don't reach here — the CDN URL points
# straight at cdn.printshelf.app and R2 serves them directly.
_LOCAL_UPLOADS = os.path.join(os.path.dirname(_BACKEND_DIR), "uploads", "photos")
os.makedirs(_LOCAL_UPLOADS, exist_ok=True)
app.mount("/uploads/photos", StaticFiles(directory=_LOCAL_UPLOADS), name="uploads")

_LOCAL_AUDIO_UPLOADS = os.path.join(os.path.dirname(_BACKEND_DIR), "uploads", "audio")
os.makedirs(_LOCAL_AUDIO_UPLOADS, exist_ok=True)
app.mount("/uploads/audio", StaticFiles(directory=_LOCAL_AUDIO_UPLOADS), name="uploads-audio")


# --- Lifecycle ---
@app.on_event("startup")
def _startup() -> None:
    init_db()
    logger.info(f"PrintShelf {APP_VERSION} started in {APP_ENV}")


# --- Health ---
@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "env": APP_ENV,
    }


# --- Auth schemas ---
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=200)
    username: str = Field(min_length=3, max_length=30)
    display_name: Optional[str] = Field(default=None, max_length=100)


class ProfileUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=100)
    bio: Optional[str] = Field(default=None, max_length=2000)
    avatar_url: Optional[str] = Field(default=None, max_length=500)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class AuthResponse(BaseModel):
    token: str
    user: dict


# --- Auth endpoints ---
@app.post("/api/auth/register", response_model=AuthResponse)
def register(body: RegisterRequest, request: Request, db: Session = Depends(get_db)) -> AuthResponse:
    if not rate_limiter.check(rate_limiter.client_ip(request), "api-register", max_attempts=5, window_secs=300):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in a few minutes.")
    user = create_user(
        db,
        email=body.email,
        password=body.password,
        username=body.username,
        display_name=body.display_name,
    )
    track(user.id, "signed_up", method="api")
    token = create_access_token(user.id)
    return AuthResponse(token=token, user=user.to_dict(include_private=True))


@app.post("/api/auth/login", response_model=AuthResponse)
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)) -> AuthResponse:
    if not rate_limiter.check(rate_limiter.client_ip(request), "api-login", max_attempts=10, window_secs=300):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in a few minutes.")
    user = authenticate_user(db, body.email, body.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_access_token(user.id)
    return AuthResponse(token=token, user=user.to_dict(include_private=True))


@app.get("/api/auth/me")
def me(user: User = Depends(get_current_user)) -> dict:
    return user.to_dict(include_private=True)


@app.patch("/api/auth/me")
def update_me(
    body: ProfileUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        if isinstance(v, str):
            v = v.strip()
        setattr(user, k, v)
    db.commit()
    db.refresh(user)
    return user.to_dict(include_private=True)


@app.post("/api/auth/api-key/regenerate")
def regen_api_key(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    new_key = regenerate_api_key(db, user)
    return {"apiKey": new_key}
