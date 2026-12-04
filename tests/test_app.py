"""Smoke tests: run the Streamlit app headlessly against a throw-away SQLite DB.

    pip install pytest && pytest -q
"""
import io
import os
import sqlite3
import sys

import pytest
import streamlit as st
from PIL import Image
from streamlit.testing.v1 import AppTest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "invoice_app.py")
sys.path.insert(0, ROOT)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """Fresh, empty database for each test."""
    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    sys.modules.pop("etl", None)          # etl builds the engine at import time
    sys.modules.pop("core", None)         # core keeps a reference to that engine
    st.cache_data.clear()
    st.cache_resource.clear()
    yield str(path)
    sys.modules.pop("etl", None)
    sys.modules.pop("core", None)
    st.cache_data.clear()
    st.cache_resource.clear()


def _run():
    at = AppTest.from_file(APP, default_timeout=120).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def _button(at, text):
    return next(b for b in at.button if text in b.label)


def _photo(size=(4000, 3000)) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_fresh_database_boots_and_loads_parts(db):
    _run()
    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*) FROM parts_rules").fetchone()[0] > 0
    cols = {r[1] for r in con.execute("PRAGMA table_info(invoice_images)")}
    assert {"category", "image_bytes"} <= cols


def test_input_combinations_do_not_crash(db):
    at = _run()
    for persons in (1, 3, 8, 17):
        for room in ("Sí", "No"):
            for traction in ("Gearless", "Con reductor"):
                at.number_input[0].set_value(persons)
                for r in at.radio:
                    if r.label.startswith("¿Con cuarto"):
                        r.set_value(room)
                    if r.label == "Tipo de tracción":
                        r.set_value(traction)
                at.run()
                assert not at.exception, (persons, room, traction, at.exception[0].value)
                for choice in ("Sí", "No"):
                    hyd = [r for r in at.radio if "hidráulico" in r.label]
                    if hyd:
                        hyd[0].set_value(choice)
                        at.run()
                        assert not at.exception, (persons, room, traction, choice)


def test_empty_parts_table_shows_warning_not_crash(db):
    at = _run()
    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM parts_rules")
    st.cache_data.clear()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("No hay partes" in w.value for w in at.warning)


def test_generate_without_images_keeps_page_alive(db):
    at = _run()
    _button(at, "Generar Invoice").click().run()
    assert not at.exception
    assert not any("imagen" in e.value for e in at.error)            # photos are optional


def test_generate_saves_and_keeps_download(db):
    at = _run()
    big = _photo()
    at.session_state["custom_images"] = [
        {"id": "a", "bytes": big, "title": "Cabina & <puerta>", "desc": "d", "category": "normal"},
        {"id": "b", "bytes": None, "title": "rota", "desc": "", "category": "normal"},
    ]
    at.text_input[0].set_value("ACME / Hnos & Cía")
    at.run()
    _button(at, "Previsualizar").click().run()
    assert not at.exception
    _button(at, "Generar Invoice").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    doc = at.session_state["last_doc"]
    assert "/" not in doc["name"] and doc["name"].endswith(".docx")

    from docx import Document
    import zipfile
    parsed = Document(io.BytesIO(doc["bytes"]))          # opens = valid Word file
    assert len(parsed.inline_shapes) >= 1
    xml = zipfile.ZipFile(io.BytesIO(doc["bytes"])).read("word/document.xml").decode("utf-8")
    assert "ACME / Hnos &amp; Cía" in xml               # special characters escaped, not dropped

    # download button survives the next interaction
    at.number_input[1].set_value(4).run()
    assert not at.exception
    assert "last_doc" in at.session_state

    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM invoice_images").fetchone()[0] == 1


@pytest.mark.parametrize("url", ["postgres://u:p@host:5432/db", "postgresql://u:p@host:5432/db"])
def test_postgres_url_is_normalised(monkeypatch, url):
    pytest.importorskip("psycopg2")
    sys.modules.pop("etl", None)
    monkeypatch.setenv("DATABASE_URL", url)
    try:
        import etl
    finally:
        sys.modules.pop("etl", None)
    assert etl.DATABASE_URL == "postgresql+psycopg2://u:p@host:5432/db"
    assert etl.engine.dialect.name == "postgresql"


def _checkbox(at, text):
    return next(c for c in at.checkbox if text in c.label)


def test_edit_mode_keeps_its_table_when_inputs_change(db):
    at = _run()
    _checkbox(at, "Habilitar edición").check().run()
    assert not at.exception, [e.value for e in at.exception]
    frozen = at.session_state["quote_edit_base"].copy()
    total_before = at.session_state["total_venta_edited"]

    at.number_input[1].set_value(3).run()          # change the number of stops
    assert not at.exception
    assert at.session_state["quote_edit_base"].equals(frozen)      # edits are not thrown away
    assert at.session_state["total_venta_edited"] == total_before
    assert any("Cambiaste datos" in w.value for w in at.warning)

    _button(at, "Recalcular tabla").click().run()
    assert not at.exception
    assert not at.session_state["quote_edit_base"].equals(frozen)
    assert not any("Cambiaste datos" in w.value for w in at.warning)


def test_hidden_preview_never_exports_an_old_quote(db):
    at = _run()
    _button(at, "Previsualizar").click().run()
    assert "invoice_lines" in at.session_state
    _button(at, "Previsualizar").click().run()      # hide it again
    at.number_input[1].set_value(5).run()
    assert not at.exception
    assert "invoice_lines" not in at.session_state
    assert "total_venta_edited" not in at.session_state


def test_admin_password_gate(db, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "secreto")
    at = _run()
    assert not [b for b in at.button if b.key == "run_etl"]      # admin tools hidden

    at.text_input(key="admin_pw").set_value("otra")
    at.button(key="admin_login_btn").click().run()
    assert any("incorrecto" in e.value for e in at.error)
    assert not [b for b in at.button if b.key == "run_etl"]

    at.text_input(key="admin_pw").set_value("secreto")
    at.button(key="admin_login_btn").click().run()
    assert not at.exception
    assert [b for b in at.button if b.key == "run_etl"]          # admin tools shown
    assert not [b for b in at.button if b.key == "admin_login_btn"]
