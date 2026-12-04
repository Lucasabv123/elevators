"""Tests for core.py: the rules, totals and Word export, with no Streamlit involved."""
import io
import json
import sqlite3
import sys
import zipfile

import pandas as pd
import pytest
from PIL import Image

from quote_cases import GOLDEN, cases, load_snapshot, summarise


@pytest.fixture()
def core(tmp_path, monkeypatch):
    """core.py connected to a fresh, empty database."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    for name in ("etl", "core"):
        sys.modules.pop(name, None)       # the engine is built at import time
    import core
    core.db_path = str(tmp_path / "test.db")
    yield core
    for name in ("etl", "core"):
        sys.modules.pop(name, None)


def _photo(size=(300, 200)) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(buf, "JPEG")
    return buf.getvalue()


def test_core_does_not_need_streamlit(core):
    src = open(core.__file__, encoding="utf-8").read()
    assert "import streamlit" not in src


def test_quotes_match_the_pinned_results(core):
    """Same parts + same inputs must keep giving the same quote."""
    golden = json.load(open(GOLDEN, encoding="utf-8"))
    parts = load_snapshot()
    all_cases = dict(cases())
    assert set(all_cases) == set(golden)
    wrong = {}
    for key, inputs in all_cases.items():
        got = summarise(core, parts, inputs)
        if got != golden[key]:
            wrong[key] = (got, golden[key])
    assert not wrong, f"{len(wrong)} of {len(golden)} quotes changed, e.g. {next(iter(wrong.items()))}"


def test_hydraulic_only_for_small_elevators(core):
    ctx = core.make_ctx(persons=8, floors=5, machine_room=True, door_type="manuales",
                        control_type="Monarch", encoder=True, hydraulic_cylinder=True, gearless=True)
    assert ctx["hydraulic_cylinder"] is False
    assert ctx["encoder"] is False                    # encoder is a Heytech-only option


def test_hand_picked_motor_is_used_only_while_it_is_offered(core):
    parts = load_snapshot()
    inputs = dict(persons=4, floors=3, machine_room=True, door_type="manuales",
                  control_type="Monarch", encoder=False, hydraulic_cylinder=False, gearless=True)
    auto = core.build_quote(parts, core.make_ctx(**inputs))
    assert not auto["motor_is_manual"]
    bigger = auto["offered"].iloc[-1]
    assert bigger["part_id"] != auto["motor"].iloc[0]["part_id"]

    picked = core.build_quote(parts, core.make_ctx(**inputs), chosen_motor_id=bigger["part_id"])
    assert picked["motor_is_manual"] and picked["motor"].iloc[0]["part_id"] == bigger["part_id"]
    assert any(bigger["description"] == ln["Description"] for ln in picked["lines"])
    assert sum("motor" in ln["Description"].lower().split() for ln in picked["lines"]) == 1

    # the same pick for the other traction type is not offered there: back to automatic
    other = core.build_quote(parts, core.make_ctx(**{**inputs, "gearless": False}),
                             chosen_motor_id=bigger["part_id"])
    assert not other["motor_is_manual"]


def test_motor_typed_in_by_hand(core):
    parts = load_snapshot()
    ctx = core.make_ctx(persons=6, floors=5, machine_room=True, door_type="manuales",
                        control_type="Monarch", encoder=False, hydraulic_cylinder=False, gearless=True)
    auto = core.build_quote(parts, ctx)
    q = core.build_quote(parts, ctx, custom_motor={"description": "MOTOR ESPECIAL", "cap_kg": 700,
                                                   "venta": 5000, "costo": 3000})
    line = next(ln for ln in q["lines"] if ln["Description"] == "MOTOR ESPECIAL")
    assert line["Unit Price (VTA)"] == "$5,000.00" and line["Costo Unitario"] == "$3,000.00"
    assert q["motor_is_manual"] and q["capacity"] == 700
    assert len(q["lines"]) == len(auto["lines"])                     # replaces the automatic motor
    hyd = core.make_ctx(persons=3, floors=3, machine_room=True, door_type="manuales", control_type="Monarch",
                        encoder=False, hydraulic_cylinder=True, gearless=True)
    assert core.build_quote(parts, hyd, custom_motor={"description": "X", "cap_kg": 700})["motor"] is None


def test_finalize_quote_recomputes_totals_and_drops_empty_rows(core):
    df = pd.DataFrame([
        {"Description": "Parte A", "Qty": 2, "Costo Unitario": "$10.00", "Unit Price (VTA)": "$1,000.00"},
        {"Description": "Añadida", "Qty": "3", "Costo Unitario": "5", "Unit Price (VTA)": "20.5"},
        {"Description": None, "Qty": None, "Costo Unitario": None, "Unit Price (VTA)": None},
    ])
    out, totals = core.finalize_quote(df)
    assert list(out.columns) == core.QUOTE_COLS
    assert len(out) == 2
    assert totals == {"venta": 2061.5, "iva": 2370.72, "costo": 35.0}
    assert out.iloc[0]["Line Total (IVA)"] == "$2,300.00"


def test_fresh_database_gets_tables_and_parts(core):
    core.init_db()
    con = sqlite3.connect(core.db_path)
    assert con.execute("SELECT COUNT(*) FROM parts_rules").fetchone()[0] > 0
    assert len(core.load_parts()) > 0


def test_archive_round_trip(core):
    core.init_db()
    inv = core.save_invoice_blob("ACME", "Quito", 4, 3, "Monarch", "manuales", True, False,
                                 "$1,000.00", 1150.0, "a.docx", b"word-bytes")
    core.save_invoice_images(inv, [{"title": "t", "desc": "d", "bytes": _photo(), "category": "normal"},
                                   {"title": "rota", "bytes": None}])
    rows = core.list_invoices()
    assert [(r["id"], r["customer"], r["grand_venta"]) for r in rows] == [(inv, "ACME", 1000.0)]
    assert core.fetch_invoice_file(inv) == ("a.docx", b"word-bytes")
    imgs = core.get_invoice_images(inv)
    assert len(imgs) == 1 and imgs[0]["title"] == "t"
    recent = core.get_recent_images()
    assert recent[0]["thumb"].startswith("data:image/jpeg;base64,")
    assert core.fetch_image_bytes([imgs[0]["id"]])[imgs[0]["id"]] == imgs[0]["image_bytes"]
    core.delete_invoice_image(imgs[0]["id"])
    assert core.get_invoice_images(inv) == []
    core.delete_invoice(inv)
    assert core.list_invoices() == []


@pytest.mark.parametrize("hydraulic", [False, True])
def test_word_file_is_valid_and_escapes_special_characters(core, hydraulic):
    parts = load_snapshot()
    q = core.build_quote(parts, core.make_ctx(
        persons=3, floors=3, machine_room=True, door_type="manuales", control_type="Monarch",
        encoder=False, hydraulic_cylinder=hydraulic, gearless=True))
    table, totals = core.finalize_quote(pd.DataFrame(q["lines"]))
    data = core.render_invoice_docx(
        is_hydraulic=hydraulic, images=[{"bytes": _photo(), "title": "Cabina & <puerta>", "desc": "d"}],
        date_str="04/12/2026", customer="ACME / Hnos & Cía", ubicacion="Quito", persons=3, floors=3,
        door_text=core.DOOR_TEXT["manuales"], machine_room=True, encoder=False, capacity=q["capacity"],
        shipping_cost=0.0, lines=table.to_dict("records"), grand_total=totals["iva"],
        grand_venta=totals["venta"], include_civil=True, specs={"pozo_dim": "1500", "tamano_ducto": "1600"},
    )
    from docx import Document
    assert len(Document(io.BytesIO(data)).inline_shapes) >= 1
    xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8")
    assert "ACME / Hnos &amp; Cía" in xml
    assert f"${totals['venta']:,.2f}" in xml          # the templates print the total sin IVA
    assert ("1600" if hydraulic else "1500") in xml     # specifications


def test_images_chosen_for_the_word_file(core):
    imgs = [{"id": i, "category": c} for i, c in enumerate(["normal", "hydraulic", "normal", None, "normal", "normal"])]
    ids = lambda xs: [x["id"] for x in xs]
    assert ids(core.pick_images_for_export(imgs, "auto", hydraulic=True)) == [1]
    assert ids(core.pick_images_for_export(imgs, "auto", hydraulic=False)) == [0, 2, 3, 4, 5]          # no cap
    assert ids(core.pick_images_for_export(imgs, "both", hydraulic=False)) == [1, 0, 2, 3, 4, 5]
    assert ids(core.pick_images_for_export(imgs[:1], "auto", hydraulic=True)) == [0]    # falls back
