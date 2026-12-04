"""Tests for the new website (webapp/): login and the page skeleton."""
import sys

import pytest
from fastapi.testclient import TestClient


def _forget_modules():
    for mod in [m for m in sys.modules if m in ("etl", "core") or m.startswith("webapp")]:
        sys.modules.pop(mod, None)


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    """Build the site against a fresh database, with the given settings."""
    def _make(**env):
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
        for name in ("SITE_PASSWORD", "APP_PASSWORD", "ALLOW_NO_LOGIN", "SECRET_KEY", "RENDER"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        _forget_modules()                             # settings are read at import time
        from webapp.main import create_app
        return TestClient(create_app(), follow_redirects=False)
    yield _make
    _forget_modules()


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


# ── Archivo ────────────────────────────────────────────────────────────────────
import io

from PIL import Image


def _photo(size=(300, 200), fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(buf, fmt)
    return buf.getvalue()


@pytest.fixture()
def site(make_client):
    """Logged-in client plus the core module it runs on."""
    with make_client(SITE_PASSWORD="secreto") as c:
        c.post("/login", data={"password": "secreto"})
        import core
        yield c, core


def _invoice(core, customer="Edificio Los Álamos", **kw):
    args = dict(customer=customer, ubicacion="Quito", P=6, F=5, control="Heytech", door_key="manuales",
                machine=True, hydraulic_cylinder=False, grand_venta=14691.94, grand_total=16895.73,
                filename=f"Invoice_{customer}.docx", file_bytes=b"word-bytes-" + customer.encode())
    args.update(kw)
    return core.save_invoice_blob(**args)


def test_empty_archive_explains_itself(site):
    c, _ = site
    r = c.get("/archivo")
    assert r.status_code == 200 and "Todavía no hay facturas guardadas" in r.text


def test_archive_lists_and_searches(site):
    c, core = site
    a = _invoice(core)
    b = _invoice(core, customer="Torre <b>Azul</b> 100%", hydraulic_cylinder=True)
    page = c.get("/archivo").text
    assert "Edificio Los Álamos" in page and "$16,895.73" in page
    assert "6 personas · 5 paradas · Heytech · puertas manuales · con cuarto de máquinas" in page
    assert "Torre &lt;b&gt;Azul&lt;/b&gt; 100%" in page and "<b>Azul</b>" not in page     # escaped
    assert "hidráulico" in page
    assert f'href="/archivo/{a}/word"' in page and f'href="/archivo/{b}"' in page
    assert "Mostrando 2 de 2" in page

    found = c.get("/archivo", params={"q": "ALAMOS"}).text           # accents and case do not matter
    assert "Edificio Los Álamos" in found and "Torre" not in found
    assert "Torre" in c.get("/archivo", params={"q": "100%"}).text
    assert "Edificio" not in c.get("/archivo", params={"q": "100%"}).text       # % is not a wildcard
    assert "Ninguna factura" in c.get("/archivo", params={"q": "zzz"}).text


def test_archive_shows_more_on_request(site):
    c, core = site
    for i in range(3):
        _invoice(core, customer=f"Cliente {i}")
    page = c.get("/archivo", params={"n": 2}).text
    assert "Mostrando 2 de 3" in page and "Ver más" in page
    assert "Ver más" not in c.get("/archivo", params={"n": 3}).text


def test_download_word(site):
    c, core = site
    inv = _invoice(core, customer="Cía Ñandú")
    r = c.get(f"/archivo/{inv}/word")
    assert r.status_code == 200 and r.content == "word-bytes-Cía Ñandú".encode()
    assert r.headers["content-type"] == core.DOCX_MIME
    assert "attachment" in r.headers["content-disposition"]
    assert "C%C3%ADa" in r.headers["content-disposition"]
    assert c.get("/archivo/999/word").status_code == 404


def test_invoice_page_photos_and_delete(site):
    c, core = site
    inv = _invoice(core)
    other = _invoice(core, customer="Otro")
    assert "no tiene imágenes" in c.get(f"/archivo/{inv}").text

    r = c.post(f"/archivo/{inv}/imagenes", data={"titulo": "Cabina", "descripcion": "vista <frontal>"},
               files=[("fotos", ("a.jpg", _photo((4000, 3000)), "image/jpeg")),
                      ("fotos", ("b.png", _photo(fmt="PNG"), "image/png")),
                      ("fotos", ("nota.txt", b"no soy una imagen", "text/plain"))])
    assert r.status_code == 303
    page = c.get(r.headers["location"]).text
    assert "2 imágenes agregadas." in page and "nota.txt" in page
    imgs = core.list_invoice_images(inv)
    assert len(imgs) == 2 and "vista &lt;frontal&gt;" in page

    first = imgs[0]["id"]
    r = c.get(f"/archivo/{inv}/imagenes/{first}")
    assert r.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(r.content)).size) <= 1600           # big photos are shrunk
    assert c.get(f"/archivo/{inv}/imagenes/{imgs[1]['id']}").headers["content-type"] == "image/png"
    assert "attachment" in c.get(f"/archivo/{inv}/imagenes/{first}?descargar=1").headers["content-disposition"]
    assert c.get(f"/archivo/{other}/imagenes/{first}").status_code == 404     # not that invoice's photo

    c.post(f"/archivo/{other}/imagenes/{first}/eliminar")                # wrong invoice: nothing happens
    assert len(core.list_invoice_images(inv)) == 2
    c.post(f"/archivo/{inv}/imagenes/{first}/eliminar")
    assert [i["id"] for i in core.list_invoice_images(inv)] == [imgs[1]["id"]]

    r = c.post(f"/archivo/{inv}/eliminar")
    assert r.status_code == 303 and r.headers["location"].startswith("/archivo?eliminada=")
    assert "Se eliminó la factura de Edificio Los Álamos" in c.get(r.headers["location"]).text
    assert core.get_invoice(inv) is None and core.get_invoice(other) is not None
    assert c.get(f"/archivo/{inv}").status_code == 404


def test_upload_without_files(site):
    c, core = site
    inv = _invoice(core)
    r = c.post(f"/archivo/{inv}/imagenes", data={"titulo": "x"})
    assert "No subiste" in c.get(r.headers["location"]).text


def test_archive_needs_login(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        import core
        inv = _invoice(core)
        assert c.get(f"/archivo/{inv}/word").status_code == 303
        assert c.get(f"/archivo/{inv}").status_code == 303
        assert c.post(f"/archivo/{inv}/eliminar").status_code == 401
        assert core.get_invoice(inv) is not None


def test_quote_data_is_kept_with_the_invoice(site):
    c, core = site
    inv = _invoice(core)
    assert core.get_quote_data(inv) is None and not core.get_invoice(inv)["has_quote"]
    core.save_quote_data(inv, {"cliente": "Álamos", "lineas": [{"Qty": 2}]})
    assert core.get_quote_data(inv) == {"cliente": "Álamos", "lineas": [{"Qty": 2}]}
    assert core.get_invoice(inv)["has_quote"]


def test_older_database_gets_the_new_column(make_client, tmp_path):
    import sqlite3
    con = sqlite3.connect(tmp_path / "test.db")
    con.execute("""CREATE TABLE invoices (id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')), customer TEXT, ubicacion TEXT, persons INTEGER,
        floors INTEGER, control_type TEXT, door_type TEXT, machine_room INTEGER, hydraulic INTEGER,
        grand_venta REAL, grand_total REAL, filename TEXT, file_bytes BLOB)""")
    con.execute("INSERT INTO invoices (customer, persons, floors, grand_venta, grand_total, filename, file_bytes)"
                " VALUES ('Antigua', 4, 3, 10, 11.5, 'a.docx', x'00')")
    con.commit(); con.close()
    with make_client(ALLOW_NO_LOGIN="1") as c:
        assert "Antigua" in c.get("/archivo").text
        assert c.get("/archivo/1").status_code == 200
