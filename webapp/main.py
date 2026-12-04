"""The new website (FastAPI + plain HTML pages).

Run locally:   uvicorn webapp.main:app --reload
The rules, database and Word export come from core.py, shared with the
Streamlit app while both exist.

Settings (environment variables):
  SITE_PASSWORD   password asked before any page is shown. Falls back to
                  APP_PASSWORD (the admin password) when it is not set.
  SECRET_KEY      optional; signs the login cookie. Derived from the password
                  when it is not set.
  ALLOW_NO_LOGIN  set to 1 to run without a password (local development only).
"""
import hashlib
import hmac
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import core

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(core.HERE, "static")          # Inter, shared with the Streamlit app
SESSION_DAYS = 30
MAX_FAILED_LOGINS = 5          # per address...
LOCK_SECONDS = 60              # ...before it has to wait this long

# Reachable without logging in
PUBLIC_PREFIXES = ("/login", "/static/", "/fonts/", "/logo.png", "/healthz")

NAV = [
    ("/", "Generar factura"),
    ("/archivo", "Archivo"),
    ("/admin", "Admin"),
]

templates = Jinja2Templates(directory=os.path.join(WEB_DIR, "templates"))


def _safe_next(target: str | None) -> str:
    """Only ever redirect to a page of this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def create_app() -> FastAPI:
    password = os.getenv("SITE_PASSWORD", "") or os.getenv("APP_PASSWORD", "")
    allow_no_login = os.getenv("ALLOW_NO_LOGIN", "") == "1"
    secret = os.getenv("SECRET_KEY", "") or hashlib.sha256(
        ("la-casa-del-ascensor:" + (password or "sin-password")).encode()).hexdigest()
    # Stored in the login cookie: changing the password logs everybody out.
    fingerprint = hmac.new(secret.encode(), password.encode(), "sha256").hexdigest()[:32]
    failures: dict[str, tuple[int, float]] = {}       # address -> (failed tries, locked until)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        core.init_db()
        yield

    app = FastAPI(title="La Casa del Ascensor", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None,
                  # No OpenTelemetry reporting: nothing collects it for this site.
                  telemetry={"tracing": False, "metrics": False, "logs": False})
    app.mount("/static", StaticFiles(directory=os.path.join(WEB_DIR, "static")), name="static")
    app.mount("/fonts", StaticFiles(directory=FONT_DIR), name="fonts")

    def logged_in(request: Request) -> bool:
        if not password:
            return allow_no_login
        return hmac.compare_digest(str(request.session.get("auth", "")), fingerprint)

    def page(request: Request, name: str, status_code: int = 200, **ctx):
        return templates.TemplateResponse(
            request, name,
            {"nav": NAV, "path": request.url.path, "logged_in": logged_in(request),
             "has_password": bool(password), **ctx},
            status_code=status_code,
        )

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if not path.startswith(PUBLIC_PREFIXES) and not logged_in(request):
            if request.method != "GET" or request.headers.get("HX-Request"):
                return PlainTextResponse("Sesión expirada. Vuelve a iniciar sesión.", status_code=401)
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login" + ("" if target == "/" else f"?next={quote(target)}"), 303)
        response = await call_next(request)
        if not path.startswith(("/static/", "/fonts/", "/logo.png")):
            response.headers["Cache-Control"] = "no-store"      # pages hold customer data
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    # Added last so it wraps require_login (the session is read before the check).
    app.add_middleware(
        SessionMiddleware, secret_key=secret, session_cookie="lca_session",
        max_age=SESSION_DAYS * 24 * 3600, same_site="lax",
        https_only=bool(os.getenv("RENDER")),          # Render always serves over https
    )

    def _client(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return PlainTextResponse("ok")

    @app.get("/logo.png", include_in_schema=False)
    def logo():
        if not os.path.exists(core.LOGO_PATH):
            return Response(status_code=404)
        if not hasattr(app.state, "logo"):
            app.state.logo = core.logo_png(core.LOGO_PATH)
        return Response(app.state.logo, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/login")
    def login_form(request: Request, next: str = "/"):
        if logged_in(request):
            return RedirectResponse(_safe_next(next), 303)
        return page(request, "login.html", next=_safe_next(next), error="")

    @app.post("/login")
    def login(request: Request, password_given: str = Form("", alias="password"), next: str = Form("/")):
        target = _safe_next(next)
        if not password:
            return page(request, "login.html", 503, next=target, error="")
        who, now = _client(request), time.time()
        tries, locked_until = failures.get(who, (0, 0.0))
        if now < locked_until:
            wait = int(locked_until - now) + 1
            return page(request, "login.html", 429, next=target,
                        error=f"Demasiados intentos. Espera {wait} segundos y vuelve a probar.")
        if hmac.compare_digest(password_given.encode(), password.encode()):
            failures.pop(who, None)
            request.session.clear()
            request.session["auth"] = fingerprint
            return RedirectResponse(target, 303)
        tries += 1
        if len(failures) > 10_000:                     # never grows without limit
            failures.clear()
        failures[who] = (0, now + LOCK_SECONDS) if tries >= MAX_FAILED_LOGINS else (tries, 0.0)
        return page(request, "login.html", 401, next=target, error="Contraseña incorrecta.")

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", 303)

    # ── Pages (filled in by the next steps of the move off Streamlit) ───────────
    @app.get("/")
    def generar(request: Request):
        return page(request, "pendiente.html", title="Nueva cotización",
                    subtitle="Completa los datos del equipo, revisa la cotización y genera el documento en Word.")

    @app.get("/archivo")
    def archivo(request: Request):
        return page(request, "pendiente.html", title="Archivo de facturas",
                    subtitle="Consulta, descarga o elimina las cotizaciones guardadas.")

    @app.get("/admin")
    def admin(request: Request):
        return page(request, "pendiente.html", title="Administración",
                    subtitle="Precios de las partes y carga de datos desde Excel.")

    return app


app = create_app()
