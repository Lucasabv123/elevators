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


PAGES = ["/", "/archivo", "/admin", "/galeria"]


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
    assert "1 a 2 de 2 facturas" in page

    found = c.get("/archivo", params={"q": "ALAMOS"}).text           # accents and case do not matter
    assert "Edificio Los Álamos" in found and "Torre" not in found
    assert "Torre" in c.get("/archivo", params={"q": "100%"}).text
    assert "Edificio" not in c.get("/archivo", params={"q": "100%"}).text       # % is not a wildcard
    assert "Ninguna factura" in c.get("/archivo", params={"q": "zzz"}).text


def _dated(core, inv_id, utc_text):
    with core.engine.begin() as conn:
        conn.execute(core.text("UPDATE invoices SET created_at = :t WHERE id = :id"), {"t": utc_text, "id": inv_id})


def test_archive_filters_by_place_and_date(site):
    c, core = site
    quito = _invoice(core, customer="Álamos", ubicacion="Quito, Av. Amazonas")
    cuenca = _invoice(core, customer="Bolívar", ubicacion="Cuenca")
    late = _invoice(core, customer="Cóndor", ubicacion="Quito norte")
    _dated(core, quito, "2026-11-10 15:00:00")
    _dated(core, cuenca, "2026-11-20 15:00:00")
    _dated(core, late, "2026-12-01 03:30:00")            # 30 Nov, 10:30 PM in Ecuador

    def names(**params):
        page = c.get("/archivo", params=params).text
        return {n for n in ("Álamos", "Bolívar", "Cóndor") if f">{n}</a>" in page}

    assert names(lugar="QUITO") == {"Álamos", "Cóndor"}
    assert names(lugar="amazonas") == {"Álamos"}
    assert names(lugar="quito", q="condor") == {"Cóndor"}
    assert names(desde="2026-11-20") == {"Bolívar", "Cóndor"}
    assert names(hasta="2026-11-20") == {"Álamos", "Bolívar"}
    assert names(desde="2026-11-30", hasta="2026-11-30") == {"Cóndor"}       # the day in Ecuador, not UTC
    assert names(desde="2026-12-01") == set()
    assert names(desde="2026-11-25", hasta="2026-11-05") == {"Álamos", "Bolívar"}   # swapped dates still work
    assert names(desde="20/11/2026", lugar="cuenca") == {"Bolívar"}
    assert names(desde="no es fecha") == {"Álamos", "Bolívar", "Cóndor"}

    page = c.get("/archivo", params={"lugar": "quito", "desde": "2026-11-01"}).text
    assert 'value="quito"' in page and 'value="2026-11-01"' in page and "Ver todas" in page
    assert "1 a 2 de 2 facturas con esa búsqueda" in page
    assert "Ninguna factura guardada coincide" in c.get("/archivo", params={"lugar": "zzz"}).text


def test_archive_filters_by_price(site):
    c, core = site
    for name, total in (("Barata", 9000.0), ("Media", 16895.73), ("Cara", 41250.0)):
        _invoice(core, customer=name, grand_total=total)

    def names(**params):
        page = c.get("/archivo", params=params).text
        return {n for n in ("Barata", "Media", "Cara") if f">{n}</a>" in page}

    page = c.get("/archivo").text
    assert 'name="min"' in page and 'min="9000" max="41300" step="100" value="9000"' in page
    assert "Ver todas" not in page                                   # handles at the ends: no filter
    assert names(min="10000") == {"Media", "Cara"}
    assert names(max="20000") == {"Barata", "Media"}
    assert names(min="10000", max="20000") == {"Media"}
    assert names(min="20000", max="10000") == {"Media"}              # swapped
    assert names(min="9000", max="41300") == {"Barata", "Media", "Cara"}
    assert names(min="abc", max="-5") == {"Barata", "Media", "Cara"}
    found = c.get("/archivo", params={"min": "10000", "q": "a"}).text
    assert 'value="10000"' in found and "Ver todas" in found and "con esa búsqueda" in found


def test_price_slider_is_hidden_when_there_is_nothing_to_slide(site):
    c, core = site
    assert 'id="precio" hidden' in c.get("/archivo").text
    _invoice(core)
    assert 'id="precio" hidden' in c.get("/archivo").text            # one price only
    assert core.slider_scale(120, 87500)["step"] == 100
    assert core.slider_scale(3, 60) == {"lo": 3, "hi": 60, "step": 1, "vmin": 3, "vmax": 60,
                                        "usable": True, "active": False}


def test_archive_has_pages(site, monkeypatch):
    c, core = site
    import webapp.archivo as archivo
    monkeypatch.setattr(archivo, "PAGE_SIZE", 2)
    for i in range(1, 6):                                # F5 is the newest
        _invoice(core, customer=f"F{i}", ubicacion="Quito" if i != 3 else "Cuenca")

    def names(page):
        return [n for n in ("F5", "F4", "F3", "F2", "F1") if f">{n}</a>" in page]

    one = c.get("/archivo").text
    assert names(one) == ["F5", "F4"] and "1 a 2 de 5 facturas" in one
    assert 'href="/archivo?pagina=2" rel="next"' in one and 'rel="prev"' not in one
    assert 'aria-current="page">1<' in one and "Ver más" not in one
    two = c.get("/archivo", params={"pagina": 2}).text
    assert names(two) == ["F3", "F2"] and 'href="/archivo" rel="prev"' in two
    three = c.get("/archivo", params={"pagina": 3}).text
    assert names(three) == ["F1"] and "5 a 5 de 5" in three and 'rel="next"' not in three
    assert names(c.get("/archivo", params={"pagina": 99}).text) == ["F1"]       # past the end: last page
    assert names(c.get("/archivo", params={"pagina": -4}).text) == ["F5", "F4"]

    found = c.get("/archivo", params={"lugar": "quito", "pagina": 2}).text       # pages keep the filters
    assert names(found) == ["F2", "F1"] and "3 a 4 de 4 facturas con esa búsqueda" in found
    assert 'href="/archivo?lugar=quito" rel="prev"' in found

    monkeypatch.setattr(archivo, "PAGE_SIZE", 25)
    assert 'aria-label="Páginas"' not in c.get("/archivo").text                  # one page: no pager


def test_page_numbers_leave_gaps():
    from webapp.archivo import _page_numbers
    assert _page_numbers(1, 1) == [1]
    assert _page_numbers(1, 12) == [1, 2, 3, None, 12]
    assert _page_numbers(6, 12) == [1, None, 4, 5, 6, 7, 8, None, 12]
    assert _page_numbers(4, 7) == [1, 2, 3, 4, 5, 6, 7]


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


# ── Generar factura ────────────────────────────────────────────────────────────
import json
import zipfile

ENTRADA = dict(persons=6, floors=5, control="Heytech", encoder=False, doors="manuales",
               machine_room=True, hydraulic=False, gearless=True, envio=0, cabina=0, costo_cabina=0)


def _pedido(**kw):
    base = dict(entrada=ENTRADA, cliente="ACME / Hnos & Cía", fecha="04/12/2026", ubicacion="Quito",
                lineas=None, specs={"pozo_dim": "1500"}, conjunto="auto", obra_civil=False, guardar=True,
                imagenes=[{"tipo": "nueva", "archivo": 0, "titulo": "Cabina & <puerta>", "desc": "d",
                           "categoria": "normal"}])
    base.update(kw)
    return base


def _generate(c, pedido, files=None):
    files = [("fotos", ("a.jpg", _photo(), "image/jpeg"))] if files is None else files
    return c.post("/generar", data={"datos": json.dumps(pedido)}, files=files or None)


def _docx_xml(data: bytes) -> str:
    return zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8")


def test_generar_page_loads(site):
    c, _ = site
    page = c.get("/").text
    assert "Nueva cotización" in page and 'id="estado"' in page and "/static/generar.js" in page
    assert c.get("/static/generar.js").status_code == 200


def test_live_quote_matches_the_rules(site):
    """The page's quote is the same one core.py computes (and the Streamlit app shows)."""
    c, core = site
    import pandas as pd
    for entrada in (ENTRADA,
                    {**ENTRADA, "persons": 3, "floors": 3, "hydraulic": True},
                    {**ENTRADA, "persons": 13, "floors": 9, "control": "Monarch", "doors": "automaticas",
                     "gearless": False, "envio": 77, "cabina": 1234.5, "costo_cabina": 800}):
        got = c.post("/cotizacion", json=entrada).json()
        ctx = core.make_ctx(persons=entrada["persons"], floors=entrada["floors"],
                            machine_room=entrada["machine_room"], door_type=entrada["doors"],
                            control_type=entrada["control"], encoder=entrada["encoder"],
                            hydraulic_cylinder=entrada["hydraulic"], gearless=entrada["gearless"])
        q = core.build_quote(core.load_parts(), ctx, cabina_price=entrada["cabina"],
                             shipping_cost=entrada["envio"], cabina_cost=entrada["costo_cabina"])
        table, totals = core.finalize_quote(pd.DataFrame(q["lines"]))
        assert got["totales"] == totals
        assert [ln["desc"] for ln in got["lineas"]] == list(table["Description"])
        assert got["hidraulico"] == entrada["hydraulic"]
        assert (got["motor"] is None) == (q["motor"] is None)
    assert got["capacidad"] == q["capacity"]


def test_quote_reacts_to_the_inputs(site):
    c, _ = site
    base = c.post("/cotizacion", json=ENTRADA).json()
    assert base["motor"] and not base["motor"]["manual"] and base["motores"]
    more = c.post("/cotizacion", json={**ENTRADA, "floors": 9}).json()
    assert more["totales"]["venta"] > base["totales"]["venta"] and more["firma"] != base["firma"]

    pick = base["motores"][-1]["id"]
    picked = c.post("/cotizacion", json={**ENTRADA, "motor_id": pick}).json()
    assert picked["motor"]["id"] == pick and picked["motor"]["manual"]
    ignored = c.post("/cotizacion", json={**ENTRADA, "motor_id": "NO-EXISTE"}).json()
    assert ignored["motor"]["id"] == base["motor"]["id"] and not ignored["motor"]["manual"]

    custom = c.post("/cotizacion", json={**ENTRADA, "motor_custom": {"desc": "MOTOR ESPECIAL", "cap": 700,
                                                                   "venta": 5000, "costo": 3000}}).json()
    assert custom["motor"]["desc"] == "MOTOR ESPECIAL"
    assert any(ln["desc"] == "MOTOR ESPECIAL" and ln["venta"] == 5000 for ln in custom["lineas"])

    big = c.post("/cotizacion", json={**ENTRADA, "persons": 8, "hydraulic": True}).json()
    assert big["hidraulico"] is False                      # only up to 3 persons and 3 stops


@pytest.mark.parametrize("bad", [{"persons": 0}, {"persons": 18}, {"floors": 51}, {"doors": "otras"},
                                 {"cabina": -1}, {"control": "Otro"}])
def test_quote_rejects_impossible_inputs(site, bad):
    c, _ = site
    assert c.post("/cotizacion", json={**ENTRADA, **bad}).status_code == 422


def test_generate_word_saves_and_can_be_reopened(site):
    c, core = site
    r = _generate(c, _pedido())
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == core.DOCX_MIME
    inv = int(r.headers["x-factura-id"])
    xml = _docx_xml(r.content)
    assert "ACME / Hnos &amp; Cía" in xml and "1500" in xml

    quote = c.post("/cotizacion", json=ENTRADA).json()
    saved = core.get_invoice(inv)
    assert saved["customer"] == "ACME / Hnos & Cía" and saved["has_quote"]
    assert saved["grand_venta"] == quote["totales"]["venta"]
    assert saved["grand_total"] == pytest.approx(quote["totales"]["iva"])
    assert f"${quote['totales']['venta']:,.2f}" in xml
    assert core.fetch_invoice_file(inv)[1] == r.content
    assert [im["title"] for im in core.list_invoice_images(inv)] == ["Cabina & <puerta>"]

    assert f'href="/?desde={inv}"' in c.get("/archivo").text
    page = c.get(f"/?desde={inv}").text
    assert "Cotización reabierta" in page
    state = json.loads(page.split('id="estado">')[1].split("</script>")[0])
    again = state["guardada"]
    assert again["cliente"] == "ACME / Hnos & Cía" and again["entrada"]["persons"] == 6
    assert again["specs"]["pozo_dim"] == "1500" and again["lineas"] is None
    assert [im["tipo"] for im in again["imagenes"]] == ["guardada"]
    assert "<puerta>" not in page                           # typed text cannot break out of the page

    # generating the reopened quote makes a second invoice with the same photo and total
    r2 = _generate(c, again, files=[])
    assert r2.status_code == 200, r2.text
    inv2 = int(r2.headers["x-factura-id"])
    assert inv2 != inv and core.get_invoice(inv2)["grand_venta"] == saved["grand_venta"]
    assert len(core.list_invoice_images(inv2)) == 1 and core.get_invoice(inv) is not None


def test_generate_with_a_table_edited_by_hand(site):
    c, core = site
    lineas = [{"desc": "Parte A", "qty": 2, "costo": 10, "venta": 1000},
              {"desc": "Añadida <b>", "qty": 3, "costo": 5, "venta": 20.5},
              {"desc": "", "qty": 0, "costo": 0, "venta": 0}]
    r = _generate(c, _pedido(lineas=lineas))
    assert r.status_code == 200, r.text
    inv = core.get_invoice(int(r.headers["x-factura-id"]))
    assert (inv["grand_venta"], inv["grand_total"]) == (2061.5, 2370.72)
    assert "$2,061.50" in _docx_xml(r.content)              # the Word shows the total sin IVA
    assert len(core.get_quote_data(inv["id"])["lineas"]) == 3


def test_generate_without_saving(site):
    c, core = site
    r = _generate(c, _pedido(guardar=False))
    assert r.status_code == 200 and "x-factura-id" not in r.headers
    assert core.count_invoices() == 0


def _shapes(docx: bytes):
    from docx import Document
    return list(Document(io.BytesIO(docx)).inline_shapes)


def test_generate_without_photos(site):
    c, core = site
    r = _generate(c, _pedido(imagenes=[]), files=[])
    assert r.status_code == 200, r.text
    assert _shapes(r.content) == [] and "x-factura-aviso" not in r.headers
    assert "{%" not in _docx_xml(r.content)
    r = _generate(c, _pedido(conjunto="hydraulic"))          # the only photo is a "normal" one
    assert r.status_code == 200 and _shapes(r.content) == []
    assert "sin%20im" in r.headers["x-factura-aviso"]
    assert core.count_invoices() == 2
    r = _generate(c, _pedido(entrada={**ENTRADA, "persons": 3, "floors": 3, "hydraulic": True}, imagenes=[]), files=[])
    assert r.status_code == 200 and _shapes(r.content) == []      # the hydraulic template too


def test_generate_with_many_photos_shown_large(site):
    c, core = site
    n = 30
    imagenes = [{"tipo": "nueva", "archivo": i, "titulo": f"Foto {i}", "desc": "", "categoria": "normal"}
                for i in range(n)]
    files = [("fotos", (f"f{i}.jpg", _photo((300, 200) if i % 2 else (200, 300)), "image/jpeg")) for i in range(n)]
    r = _generate(c, _pedido(imagenes=imagenes), files=files)
    assert r.status_code == 200, r.text
    shapes = _shapes(r.content)
    assert len(shapes) == n
    wide, tall = shapes[1], shapes[0]
    assert round(wide.width.mm) == 150 and round(wide.height.mm) == 100       # fills the page width
    assert round(tall.height.mm) == 110 and round(tall.width.mm) == 73        # tall photos stop at 110 mm
    inv = int(r.headers["x-factura-id"])
    assert len(core.list_invoice_images(inv)) == n


def test_generate_refuses_a_broken_photo(site):
    c, core = site
    r = _generate(c, _pedido(), files=[("fotos", ("nota.jpg", b"no soy una imagen", "image/jpeg"))])
    assert r.status_code == 400 and "nota.jpg" in r.json()["error"]
    assert core.count_invoices() == 0


def test_generate_hydraulic_uses_its_own_template_and_photos(site):
    c, core = site
    pedido = _pedido(entrada={**ENTRADA, "persons": 3, "floors": 3, "hydraulic": True},
                     specs={"tamano_ducto": "1600", "pozo_dim": "no-va"},
                     imagenes=[{"tipo": "nueva", "archivo": 0, "titulo": "h", "desc": "", "categoria": "hydraulic"},
                               {"tipo": "nueva", "archivo": 1, "titulo": "n", "desc": "", "categoria": "normal"}])
    r = _generate(c, pedido, files=[("fotos", ("h.jpg", _photo(), "image/jpeg")),
                                    ("fotos", ("n.png", _photo(fmt="PNG"), "image/png"))])
    assert r.status_code == 200, r.text
    xml = _docx_xml(r.content)
    assert "1600" in xml and "no-va" not in xml
    from docx import Document
    assert len(Document(io.BytesIO(r.content)).inline_shapes) == 1       # only the hydraulic photo
    inv = int(r.headers["x-factura-id"])
    assert core.get_invoice(inv)["hydraulic"] and len(core.list_invoice_images(inv)) == 2


def test_generate_rejects_bad_requests(site):
    c, _ = site
    assert c.post("/generar", data={"datos": "{no es json"}).status_code == 400
    assert _generate(c, _pedido(entrada={**ENTRADA, "persons": 99})).status_code == 400
    too_many = [{"tipo": "guardada", "id": i, "titulo": "", "desc": "", "categoria": "normal"} for i in range(301)]
    assert _generate(c, _pedido(imagenes=too_many)).status_code == 400


def test_photo_library_and_thumbnails(site):
    c, core = site
    assert c.get("/imagenes/biblioteca").json() == {"imagenes": []}
    inv = _invoice(core)
    core.save_invoice_images(inv, [{"title": "cabina", "desc": "x", "bytes": _photo((1200, 900)), "category": "normal"}])
    lib = c.get("/imagenes/biblioteca").json()["imagenes"]
    assert [(im["title"], im["category"]) for im in lib] == [("cabina", "normal")]
    r = c.get(f"/imagenes/{lib[0]['id']}/miniatura")
    assert r.headers["content-type"] == "image/jpeg" and max(Image.open(io.BytesIO(r.content)).size) <= 320
    assert c.get("/imagenes/999/miniatura").status_code == 404

    # a saved photo can be reused in a new invoice
    pedido = _pedido(imagenes=[{"tipo": "guardada", "id": lib[0]["id"], "titulo": "cabina", "desc": "",
                                "categoria": "normal"}])
    assert _generate(c, pedido, files=[]).status_code == 200


def test_custom_motor_can_be_kept_for_future_quotes(site):
    c, core = site
    before = len(core.load_parts())
    r = c.post("/motores", json={**ENTRADA, "motor_custom": {"desc": "MOTOR NUEVO 900KG", "cap": 900,
                                                           "venta": 4000, "costo": 2500}})
    assert r.status_code == 200
    part_id = r.json()["id"]
    assert len(core.load_parts()) == before + 1
    q = c.post("/cotizacion", json={**ENTRADA, "motor_id": part_id}).json()
    assert q["motor"]["id"] == part_id and q["motor"]["manual"]
    assert any(m["id"] == part_id for m in q["todos_los_motores"])
    assert c.post("/motores", json=ENTRADA).status_code == 400


def test_reopening_an_invoice_without_quote_data(site):
    c, core = site
    inv = _invoice(core)
    page = c.get(f"/?desde={inv}").text
    assert "no se puede reabrir" in page and "Cotización reabierta" not in page
    assert f"/?desde={inv}" not in c.get("/archivo").text


def test_generar_actions_need_login(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        assert c.post("/cotizacion", json=ENTRADA).status_code == 401
        assert c.post("/generar", data={"datos": "{}"}).status_code == 401
        assert c.post("/motores", json=ENTRADA).status_code == 401
        assert c.get("/imagenes/biblioteca").status_code == 303


# ── Admin ──────────────────────────────────────────────────────────────────────
def _prices_form(core, **changes):
    from webapp.admin import _table_signature
    parts = core.load_parts()
    form = {"firma": _table_signature(parts)}
    for i, r in enumerate(parts.to_dict("records")):
        form[f"costo_{i}"] = str(r["costo"])
        form[f"venta_{i}"] = str(r["venta"])
    form.update(changes)
    return form


def test_admin_is_open_when_there_is_no_separate_admin_password(site):
    c, _ = site
    page = c.get("/admin").text
    assert "Guardar cambios" in page and "Cargar ahora" in page


def test_admin_asks_for_its_own_password(make_client):
    with make_client(SITE_PASSWORD="secreto", APP_PASSWORD="jefe") as c:
        c.post("/login", data={"password": "secreto"})
        import core
        page = c.get("/admin").text
        assert "Password de admin" in page and "Guardar cambios" not in page
        before = core.load_parts()["venta"].tolist()
        assert c.post("/admin/precios", data=_prices_form(core, venta_0="1")).status_code == 303
        assert c.post("/admin/excel").status_code == 303
        assert core.load_parts()["venta"].tolist() == before          # nothing changed without the password

        r = c.post("/admin/entrar", data={"password": "secreto"})     # the site password is not enough
        assert r.status_code == 401 and "incorrecto" in r.text
        assert c.post("/admin/entrar", data={"password": "jefe"}).status_code == 303
        assert "Guardar cambios" in c.get("/admin").text


def test_admin_and_quote_tables_have_price_sliders(site):
    c, core = site
    page = c.get("/admin").text
    assert 'id="precio-partes" data-rows="#precios tbody tr"' in page and "<tr data-price=" in page
    assert 'data-filter-count="#precios tbody tr"' in page
    page = c.get("/").text
    assert 'id="quote-price" data-rows="#quote-body tr[data-price]"' in page


def test_admin_edits_prices(site):
    c, core = site
    before = core.load_parts()
    r = c.post("/admin/precios", data=_prices_form(core, costo_0="10.5", venta_0="100", venta_1="", costo_2="abc",
                                                   venta_3="-5"))
    assert r.status_code == 303
    assert "1 parte actualizada." in c.get(r.headers["location"]).text
    after = core.load_parts()
    assert (after.loc[0, "costo"], after.loc[0, "venta"]) == (10.5, 100.0)
    assert after.loc[0, "iva"] == pytest.approx(115.0)                  # IVA follows the sale price
    for row in (1, 2, 3):                                               # blank, text and negative keep the old price
        assert after.loc[row, ["costo", "venta", "iva"]].tolist() == before.loc[row, ["costo", "venta", "iva"]].tolist()
    assert len(after) == len(before) and list(after.columns) == list(before.columns)

    # the new price is used by the next quote
    motors = c.post("/cotizacion", json=ENTRADA).json()["todos_los_motores"]
    assert any(m["id"] == str(after.loc[0, "part_id"]) and m["venta"] == 100.0 for m in motors)

    r = c.post("/admin/precios", data=_prices_form(core))
    assert "No había cambios" in c.get(r.headers["location"]).text


def test_admin_refuses_prices_for_a_list_that_changed(site):
    c, core = site
    form = _prices_form(core, venta_0="1")
    core.add_part({"part_id": "NUEVA", "description": "x", "costo": 1, "venta": 2, "iva": 2.3,
                   "qty_formula": "1", "condition_expr": "False"})
    r = c.post("/admin/precios", data=form)
    assert r.status_code == 409 and "cambió mientras editabas" in r.text
    assert core.load_parts().loc[0, "venta"] != 1


def test_admin_reloads_the_excel(site):
    c, core = site
    n = len(core.load_parts())
    core.add_part({"part_id": "NUEVA", "description": "x", "costo": 1, "venta": 2, "iva": 2.3,
                   "qty_formula": "1", "condition_expr": "False"})
    r = c.post("/admin/excel")
    assert "Carga completada" in c.get(r.headers["location"]).text
    assert len(core.load_parts()) == n


def test_no_login_setting_wins_but_admin_keeps_its_password(make_client):
    with make_client(ALLOW_NO_LOGIN="1", SITE_PASSWORD="secreto", APP_PASSWORD="jefe") as c:
        page = c.get("/")
        assert page.status_code == 200 and "Nueva cotización" in page.text and "Salir" not in page.text
        assert c.get("/archivo").status_code == 200
        admin = c.get("/admin").text
        assert "Password de admin" in admin and "Guardar cambios" not in admin
        assert c.post("/admin/entrar", data={"password": "jefe"}).status_code == 303
        assert "Guardar cambios" in c.get("/admin").text


# ── Galería ──────────────────────────────────────────────────────────────────
def _gallery_ids(page: str) -> list[int]:
    import re
    return [int(x) for x in re.findall(r'<input type="checkbox" value="(\d+)"', page)]


def test_gallery_shows_every_photo_once_and_takes_uploads(site):
    c, core = site
    assert "Todavía no hay imágenes guardadas" in c.get("/galeria").text
    same = _photo()
    r = c.post("/galeria", data={"titulo": "", "tipo": "hydraulic"},
               files=[("fotos", ("Cabina <1>.jpg", same, "image/jpeg")),
                      ("fotos", ("nota.txt", b"no soy una imagen", "text/plain"))])
    assert r.status_code == 303 and "1%20imagen%20agregada" in r.headers["location"] and "nota.txt" in r.headers["location"]
    inv = _invoice(core)
    core.save_invoice_images(inv, [{"title": "De factura", "desc": "d", "bytes": same},              # the same photo again
                                   {"title": "Otra", "desc": "", "bytes": _photo((320, 200))}])
    page = c.get("/galeria").text
    ids = _gallery_ids(page)
    assert len(ids) == 2 and "1 a 2 de 2 imágenes" in page
    assert "Cabina &lt;1&gt;" not in page and "De factura" in page       # the newest copy stands for the photo
    assert c.get(f"/galeria/{ids[0]}").headers["content-type"] == "image/jpeg"
    assert "attachment" in c.get(f"/galeria/{ids[0]}?descargar=1").headers["content-disposition"]
    assert c.get("/galeria/9999").status_code == 404
    assert c.get(f"/imagenes/{ids[0]}/miniatura").status_code == 200

    r = c.post("/galeria", data={"tipo": "normal", "tipo_nuevo": "Obra civil"},
               files=[("fotos", ("zanja.png", _photo((100, 80), "PNG"), "image/png"))])
    assert r.status_code == 303
    only = c.get("/galeria", params={"tipo": "Obra civil"}).text
    assert len(_gallery_ids(only)) == 1 and "zanja" in only and 'value="Obra civil" selected' in only
    assert "No hay imágenes de ese tipo" in c.get("/galeria", params={"tipo": "nada"}).text
    assert c.post("/galeria", data={"tipo": "normal"}).headers["location"].startswith("/galeria?error=")


def test_gallery_delete_removes_every_copy(site):
    c, core = site
    same = _photo()
    core.save_gallery_images([{"title": "g", "bytes": same}])
    inv = _invoice(core)
    core.save_invoice_images(inv, [{"title": "copia", "bytes": same}, {"title": "otra", "bytes": _photo((90, 90))}])
    ids = _gallery_ids(c.get("/galeria").text)
    assert len(ids) == 2
    top = [i["id"] for i in core.list_invoice_images(inv) if i["title"] == "copia"][0]
    assert c.post(f"/galeria/{top}/eliminar").status_code == 303
    assert len(_gallery_ids(c.get("/galeria").text)) == 1
    assert [i["title"] for i in core.list_invoice_images(inv)] == ["otra"]
    assert "ya%20no%20existe" in c.post(f"/galeria/{top}/eliminar").headers["location"]


def test_gallery_gives_older_photos_their_fingerprint(site):
    c, core = site
    same = _photo()
    core.save_gallery_images([{"title": "a", "bytes": same}, {"title": "b", "bytes": same}])
    with core.engine.begin() as conn:
        conn.execute(core.text("UPDATE invoice_images SET sha1 = NULL"))        # as stored before this change
    assert len(_gallery_ids(c.get("/galeria").text)) == 1
    assert len(c.get("/imagenes/biblioteca").json()["imagenes"]) == 1


def test_gallery_photo_can_go_into_a_word_file(site):
    c, core = site
    c.post("/galeria", data={"tipo": "normal"}, files=[("fotos", ("cabina.jpg", _photo(), "image/jpeg"))])
    photo = _gallery_ids(c.get("/galeria").text)[0]
    pedido = _pedido(imagenes=[{"tipo": "guardada", "id": photo, "titulo": "cabina", "desc": "", "categoria": "normal"}])
    r = _generate(c, pedido, files=[])
    assert r.status_code == 200 and len(_shapes(r.content)) == 1
    assert len(_gallery_ids(c.get("/galeria").text)) == 1                  # still one photo, not two


def test_gallery_needs_login(make_client):
    with make_client(SITE_PASSWORD="secreto") as c:
        assert c.get("/galeria/1").status_code == 303
        assert c.post("/galeria/1/eliminar").status_code == 401


# ── Wording of the Word document and its preview ───────────────────────────────
def _docx_text(data: bytes) -> str:
    import io
    from docx import Document
    return Document(io.BytesIO(data)).element.xml


def _paragraph(client, starts: str, hidraulico: int = 0) -> dict:
    secciones = client.get(f"/textos?hidraulico={hidraulico}").json()["secciones"]
    return next(p for sec in secciones for p in sec["parrafos"] if p["texto"].startswith(starts))


def _generar(client, **extra):
    import json
    datos = {"entrada": {"persons": 6, "floors": 5}, "cliente": "Ana", "guardar": False, **extra}
    return client.post("/generar", data={"datos": json.dumps(datos)})


def test_document_wording_is_listed_by_section(make_client):
    with make_client(ALLOW_NO_LOGIN="1") as c:
        for hidraulico, n in ((0, 6), (1, 8)):
            secciones = c.get(f"/textos?hidraulico={hidraulico}").json()["secciones"]
            assert len(secciones) == n
            assert secciones[0]["titulo"] == "Carta de presentación"
            textos = [p["texto"] for sec in secciones for p in sec["parrafos"]]
            assert "Atentamente;" in textos
            assert not any("{{" in t or "{%" in t for t in textos)
            assert any("[paradas]" in t for t in textos)


def test_wording_changed_for_one_document(make_client):
    with make_client(ALLOW_NO_LOGIN="1") as c:
        firma = _paragraph(c, "Atentamente")
        linea = _paragraph(c, "1.- Ascensor")
        r = _generar(c, textos={firma["id"]: "Saludos & {{ x }} <b>",
                                linea["id"]: "Equipo para [paradas] pisos, cliente [cliente]",
                                "t9-9-deadbeef": "no existe"})
        assert r.status_code == 200
        xml = _docx_text(r.content)
        assert xml.count("Saludos &amp; { { x } } &lt;b&gt;") == 2       # both copies of the text box
        assert "Atentamente;" not in xml
        assert xml.count("Equipo para 5 pisos, cliente Ana") == 2
        # untouched without changes
        assert "Atentamente;" in _docx_text(_generar(c).content)


def test_standard_wording_needs_admin_and_applies_to_new_documents(make_client):
    with make_client(SITE_PASSWORD="secreto", APP_PASSWORD="admin") as c:
        c.post("/login", data={"password": "secreto"})
        firma = _paragraph(c, "Gerente de Ventas")
        body = {"hidraulico": False, "textos": {firma["id"]: "Gerente General"}}
        assert c.post("/admin/textos", json=body).status_code == 403
        c.post("/admin/entrar", data={"password": "admin"})
        assert c.post("/admin/textos", json=body).json() == {"guardados": 1}
        again = _paragraph(c, "Gerente General")
        assert again["id"] == firma["id"] and again["original"] == "Gerente de Ventas"
        assert "Gerente General" in _docx_text(_generar(c).content)
        # this document's own change wins over the standard
        assert "Directora" in _docx_text(_generar(c, textos={firma["id"]: "Directora"}).content)
        # putting the original back clears the standard
        body["textos"][firma["id"]] = "Gerente de Ventas"
        assert c.post("/admin/textos", json=body).json() == {"guardados": 0}
        assert "Gerente de Ventas" in _docx_text(_generar(c).content)


def test_preview_returns_page_pictures(make_client):
    import json
    import doc_text
    if not doc_text.preview_available():
        pytest.skip("LibreOffice or pdftoppm is not installed here")
    with make_client(ALLOW_NO_LOGIN="1") as c:
        r = c.post("/vista-previa", data={"datos": json.dumps({"entrada": {"persons": 6, "floors": 5}})})
        assert r.status_code == 200
        paginas = r.json()["paginas"]
        assert len(paginas) >= 3 and all(p.startswith("data:image/jpeg;base64,") for p in paginas)
        import core
        assert core.count_invoices() == 0                              # a preview saves nothing


def test_scripts_and_styles_carry_a_version(site):
    import re
    c, _ = site
    for path, files in (("/", ["app.css", "app.js", "generar.js"]), ("/galeria", ["galeria.js"])):
        page = c.get(path).text
        for name in files:
            found = re.search(rf'/static/{re.escape(name)}\?v=([0-9a-f]{{10}})"', page)
            assert found, name
            assert c.get(f"/static/{name}?v={found.group(1)}").status_code == 200


import re


def test_browsers_keep_scripts_and_photos(site):
    c, core = site
    # scripts and styles carry ?v=<content>: kept for good; without it the browser asks each time
    link = re.search(r'/static/app\.css\?v=\w+', c.get("/archivo").text).group(0)
    assert "immutable" in c.get(link).headers["cache-control"]
    assert c.get("/static/app.css").headers["cache-control"] == "no-cache"
    assert "immutable" in c.get("/fonts/inter-latin-wght-normal.woff2").headers["cache-control"]
    # pages are never kept, photos are (in that browser only)
    assert c.get("/archivo").headers["cache-control"] == "no-store"
    core.save_gallery_images([{"title": "cabina", "desc": "", "bytes": _photo((1200, 900)), "category": "normal"}])
    image_id = core.gallery_images()[0][0]["id"]
    for path in (f"/imagenes/{image_id}/miniatura", f"/galeria/{image_id}"):
        assert c.get(path).headers["cache-control"].startswith("private, max-age=")
    # a deleted photo is not served from the server's memory of small pictures
    assert c.post(f"/galeria/{image_id}/eliminar").status_code == 303
    assert c.get(f"/imagenes/{image_id}/miniatura").status_code == 404
    assert c.get(f"/imagenes/{image_id}/miniatura").headers["cache-control"] == "no-store"
