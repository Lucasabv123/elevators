"""Tests for the new website (webapp/): login and the page skeleton."""
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    """Build the site against a fresh database, with the given settings."""
    def _make(**env):
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
        for name in ("SITE_PASSWORD", "APP_PASSWORD", "ALLOW_NO_LOGIN", "SECRET_KEY", "RENDER"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        for mod in ("etl", "core", "webapp.main"):
            sys.modules.pop(mod, None)                # settings are read at import time
        from webapp.main import create_app
        return TestClient(create_app(), follow_redirects=False)
    yield _make
    for mod in ("etl", "core", "webapp.main"):
        sys.modules.pop(mod, None)


PAGES = ["/", "/archivo", "/admin"]


@pytest.mark.parametrize("path", PAGES)
def test_pages_need_login(make_client, path):
    with make_client(SITE_PASSWORD="secreto") as c:
        r = c.get(path)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/login")
        assert "En construcción" not in r.text


def test_login_flow(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        r = c.get("/archivo")
        assert r.headers["location"] == "/login?next=/archivo"
        assert c.get("/login").status_code == 200

        r = c.post("/login", data={"password": "otra", "next": "/archivo"})
        assert r.status_code == 401 and "Contraseña incorrecta" in r.text
        assert c.get("/archivo").status_code == 303           # still locked out

        r = c.post("/login", data={"password": "secreto", "next": "/archivo"})
        assert (r.status_code, r.headers["location"]) == (303, "/archivo")
        for path in PAGES:
            r = c.get(path)
            assert r.status_code == 200 and "Salir" in r.text
            assert r.headers["cache-control"] == "no-store"
        assert c.get("/login").status_code == 303             # already in

        assert c.post("/logout").headers["location"] == "/login"
        assert c.get("/").status_code == 303


def test_login_cookie_is_not_readable_by_scripts(make_client):
    with make_client(SITE_PASSWORD="secreto", RENDER="true") as c:
        r = c.post("/login", data={"password": "secreto"})
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie and "secure" in cookie


def test_changing_the_password_logs_everybody_out(make_client):
    with make_client(SITE_PASSWORD="secreto", SECRET_KEY="k") as c:
        c.post("/login", data={"password": "secreto"})
        assert c.get("/").status_code == 200
        cookies = dict(c.cookies)
    with make_client(SITE_PASSWORD="nueva", SECRET_KEY="k") as c2:
        c2.cookies.update(cookies)
        assert c2.get("/").status_code == 303


def test_forged_cookie_is_rejected(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        c.cookies.set("lca_session", "eyJhdXRoIjogIngifQ==.aaaa.bbbb")
        assert c.get("/").status_code == 303


def test_too_many_wrong_passwords_have_to_wait(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        for _ in range(5):
            assert c.post("/login", data={"password": "x"}).status_code == 401
        r = c.post("/login", data={"password": "secreto"})     # even the right one waits
        assert r.status_code == 429 and "Demasiados intentos" in r.text
        assert c.get("/").status_code == 303


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example"])
def test_login_never_redirects_to_another_site(make_client, target):
    with make_client(SITE_PASSWORD="secreto") as c:
        r = c.post("/login", data={"password": "secreto", "next": target})
        assert r.headers["location"] == "/"


def test_admin_password_is_used_when_no_site_password(make_client):
    with make_client(APP_PASSWORD="admin123") as c:
        assert c.get("/").status_code == 303
        assert c.post("/login", data={"password": "admin123"}).status_code == 303
        assert c.get("/").status_code == 200


def test_without_any_password_the_site_stays_closed(make_client):
    with make_client() as c:
        assert c.get("/").status_code == 303
        r = c.get("/login")
        assert r.status_code == 200 and "SITE_PASSWORD" in r.text
        assert c.post("/login", data={"password": ""}).status_code == 503
        assert c.get("/").status_code == 303


def test_local_development_can_run_without_login(make_client):
    with make_client(ALLOW_NO_LOGIN="1") as c:
        r = c.get("/")
        assert r.status_code == 200 and "Nueva cotización" in r.text


def test_posts_without_login_are_refused(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        assert c.post("/logout").status_code == 401
        assert c.post("/cualquier-cosa").status_code == 401


def test_public_files_and_health_check(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        assert c.get("/healthz").text == "ok"
        assert c.get("/static/app.css").status_code == 200
        assert c.get("/fonts/inter-latin-wght-normal.woff2").status_code == 200
        r = c.get("/logo.png")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert c.get("/docs").status_code == 303               # no public API pages


def test_database_is_ready_after_start(make_client):
    with make_client(ALLOW_NO_LOGIN="1"):
        import core
        assert len(core.load_parts()) > 0
