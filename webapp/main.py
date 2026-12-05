"""The new website (FastAPI + plain HTML pages).

Run locally:   uvicorn webapp.main:app --reload
The rules, database and Word export come from core.py, shared with the
Streamlit app while both exist.

Settings (environment variables):
  SITE_PASSWORD   password asked before any page is shown. Falls back to
                  APP_PASSWORD (the admin password) when it is not set.
  SECRET_KEY      optional; signs the login cookie. Derived from the password
                  when it is not set.
  ALLOW_NO_LOGIN  set to 1 to open the site without a password: anyone with the
                  link can then see and delete invoices. APP_PASSWORD, if set,
                  still protects the Admin page.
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
from webapp import admin, archivo, galeria, generar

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
    ("/galeria", "Galería"),
]

class LoginGuard:
    """Slows down password guessing: a few wrong tries make that address wait."""

    def __init__(self):
        self.failures: dict[str, tuple[int, float]] = {}     # address -> (failed tries, locked until)

    @staticmethod
    def who(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")

    def wait(self, request: Request) -> int:
        """Seconds this address still has to wait (0 = may try)."""
        _, locked_until = self.failures.get(self.who(request), (0, 0.0))
        left = locked_until - time.time()
        return int(left) + 1 if left > 0 else 0

    def failed(self, request: Request):
        who = self.who(request)
        tries = self.failures.get(who, (0, 0.0))[0] + 1
        if len(self.failures) > 10_000:                      # never grows without limit
            self.failures.clear()
        self.failures[who] = (0, time.time() + LOCK_SECONDS) if tries >= MAX_FAILED_LOGINS else (tries, 0.0)

    def passed(self, request: Request):
        self.failures.pop(self.who(request), None)


templates = Jinja2Templates(directory=os.path.join(WEB_DIR, "templates"))


def _safe_next(target: str | None) -> str:
    """Only ever redirect to a page of this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def create_app() -> FastAPI:
    allow_no_login = os.getenv("ALLOW_NO_LOGIN", "") == "1"
    # ALLOW_NO_LOGIN=1 opens the site to anyone with the link, whatever else is set.
    password = "" if allow_no_login else (os.getenv("SITE_PASSWORD", "") or os.getenv("APP_PASSWORD", ""))
    secret = os.getenv("SECRET_KEY", "") or hashlib.sha256(
        ("la-casa-del-ascensor:" + (password or "sin-password")).encode()).hexdigest()
    # Stored in the login cookie: changing the password logs everybody out.
    fingerprint = hmac.new(secret.encode(), password.encode(), "sha256").hexdigest()[:32]
    guard = LoginGuard()
    # The admin page asks for APP_PASSWORD on top of the login, when it is a different password.
    admin_password = os.getenv("APP_PASSWORD", "")
    if admin_password == password:
        admin_password = ""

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

    # Changes whenever a script or style sheet does, so browsers never keep an old copy.
    digest = hashlib.sha1()
    static_dir = os.path.join(WEB_DIR, "static")
    for filename in sorted(os.listdir(static_dir)):
        with open(os.path.join(static_dir, filename), "rb") as f:
            digest.update(filename.encode() + f.read())
    static_version = digest.hexdigest()[:10]

    def page(request: Request, name: str, status_code: int = 200, **ctx):
        return templates.TemplateResponse(
            request, name,
            {"nav": NAV, "path": request.url.path, "logged_in": logged_in(request), "v": static_version,
             "has_password": bool(password), **ctx},
            status_code=status_code,
        )

    app.state.render = page
    app.state.guard = guard
    app.state.admin_password = admin_password
    app.state.admin_fingerprint = hmac.new(secret.encode(), ("admin:" + admin_password).encode(), "sha256").hexdigest()[:32]
    app.include_router(admin.router)
    app.include_router(archivo.router)
    app.include_router(galeria.router)
    app.include_router(generar.router)

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if not path.startswith(PUBLIC_PREFIXES) and not logged_in(request):
            if request.method != "GET" or request.headers.get("HX-Request"):
                return PlainTextResponse("Sesión expirada. Vuelve a iniciar sesión.", status_code=401)
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login" + ("" if target == "/" else f"?next={quote(target)}"), 303)
        response = await call_next(request)
        if path.startswith(("/static/", "/fonts/")):
            # Scripts and styles are linked with ?v=<their content>, and the font never
            # changes: the browser keeps them instead of asking again on every page.
            if response.status_code == 200:
                versioned = path.startswith("/fonts/") or request.query_params.get("v") == static_version
                response.headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable" if versioned else "no-cache")
        elif "cache-control" not in response.headers:
            # Pages hold customer data. Photos say for themselves how long they may be kept.
            response.headers["Cache-Control"] = "no-store"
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
        wait = guard.wait(request)
        if wait:
            return page(request, "login.html", 429, next=target,
                        error=f"Demasiados intentos. Espera {wait} segundos y vuelve a probar.")
        if hmac.compare_digest(password_given.encode(), password.encode()):
            guard.passed(request)
            request.session.clear()
            request.session["auth"] = fingerprint
            return RedirectResponse(target, 303)
        guard.failed(request)
        return page(request, "login.html", 401, next=target, error="Contraseña incorrecta.")

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", 303)

    return app


app = create_app()
