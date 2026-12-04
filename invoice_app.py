#!/usr/bin/env python3
import etl
import os
import io
import re
import pandas as pd
import streamlit as st
from math import ceil
from docxtpl import DocxTemplate, InlineImage
from docx.shared import Mm
import sqlalchemy as sa
from PIL import Image, ImageOps
import base64
from sqlalchemy import text
import math
from uuid import uuid4
import numpy as np

# ── Configuration ─────────────────────────────────────────────────────────────
HERE     = os.path.dirname(os.path.abspath(__file__))
DB_PATH  = os.path.join(HERE, "elevators.db")
TEMPLATE_TRACTION  = os.path.join(HERE, "invoice_template.docx")
TEMPLATE_HYDRAULIC = os.path.join(HERE, "invoice_template_hydraulic.docx")
IMG_DIR  = os.path.join(HERE, "images")
LOGO_PATH = os.path.join(IMG_DIR, "logo.png")   # <— define it here
BAD_WORDS_RE = re.compile(r"\b(?:bancada|soporte|base|montaje|kit|accesorio)\b", re.IGNORECASE)
# One shared engine/connection pool for the whole app (etl.py builds it and
# handles "postgres://" URLs and dropped idle connections).
DATABASE_URL = etl.DATABASE_URL
engine   = etl.engine

# Uploaded photos are shrunk to this size before being kept in memory / DB.
MAX_IMAGE_SIDE = 1600
THUMB_SIDE     = 160


def _ensure_invoice_images_columns():
    # Add columns older databases may be missing (works for SQLite & Postgres)
    blob_type = "BYTEA" if engine.dialect.name == "postgresql" else "BLOB"
    wanted = {"category": "TEXT", "image_bytes": blob_type}
    try:
        with engine.begin() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("invoice_images")}
            for name, typ in wanted.items():
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE invoice_images ADD COLUMN {name} {typ}"))
    except Exception:
        # ignore if it already exists or DB doesn’t support ALTER in this context
        pass

def _run_schema():
    from sqlalchemy import text
    d = engine.dialect.name  # 'postgresql' or 'sqlite' (or others)

    if d == "postgresql":
        parts_rules_sql = """
        CREATE TABLE IF NOT EXISTS parts_rules (
            part_id TEXT,
            description TEXT,
            qty_formula TEXT,
            condition_expr TEXT,
            costo DOUBLE PRECISION,
            venta DOUBLE PRECISION,
            iva DOUBLE PRECISION,
            unit_weight DOUBLE PRECISION
        )"""
        invoices_sql = """
        CREATE TABLE IF NOT EXISTS invoices (
            id BIGSERIAL PRIMARY KEY,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            customer TEXT,
            ubicacion TEXT,
            persons INTEGER,
            floors INTEGER,
            control_type TEXT,
            door_type TEXT,
            machine_room BOOLEAN,
            hydraulic BOOLEAN,
            grand_venta DOUBLE PRECISION,
            grand_total DOUBLE PRECISION,
            filename TEXT,
            file_bytes BYTEA
        )"""

        images_sql = """
        CREATE TABLE IF NOT EXISTS invoice_images (
          id BIGSERIAL PRIMARY KEY,
          invoice_id BIGINT NOT NULL,
          title TEXT,
          description TEXT,
          category TEXT,
          image_bytes BYTEA
        )"""
    else:  # SQLite (default local)
        parts_rules_sql = """
        CREATE TABLE IF NOT EXISTS parts_rules (
            part_id TEXT,
            description TEXT,
            qty_formula TEXT,
            condition_expr TEXT,
            costo REAL,
            venta REAL,
            iva REAL,
            unit_weight REAL
        )"""
        invoices_sql = """
        CREATE TABLE IF NOT EXISTS invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            customer TEXT,
            ubicacion TEXT,
            persons INTEGER,
            floors INTEGER,
            control_type TEXT,
            door_type TEXT,
            machine_room INTEGER,
            hydraulic INTEGER,
            grand_venta REAL,
            grand_total REAL,
            filename TEXT,
            file_bytes BLOB
        )"""
        images_sql = """
        CREATE TABLE IF NOT EXISTS invoice_images (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          invoice_id INTEGER NOT NULL,
          title TEXT,
          description TEXT,
          category TEXT,
          image_bytes BLOB
        )"""

    with engine.begin() as conn:
        conn.execute(text(parts_rules_sql))
        conn.execute(text(invoices_sql))
        conn.execute(text(images_sql))
    _ensure_invoice_images_columns()



# regex for weight fallback
WEIGHT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*kg", flags=re.IGNORECASE)

MOTOR_GROUPS = {
    "AKIS-VF3X 9KW": "double_drum_990",
    "AKIS-ZF603KW/DT": "double_drum_250",
}

def _parts_count() -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM parts_rules")).scalar() or 0)


@st.cache_resource
def init_db():
    """Runs once per server start (not on every click)."""
    _run_schema()
    # A brand-new database has no parts yet: load them from the Excel so the
    # app is usable right away instead of showing an empty/broken page.
    try:
        if _parts_count() == 0 and os.path.exists(etl.EXCEL_FILE):
            etl.load_excel_to_db()
    except Exception:
        pass
    return True

DB_READY = init_db()
#helpers
def _blob(x):
    # Postgres returns memoryview for BYTEA; SQLite returns bytes
    try:
        if isinstance(x, memoryview):
            return x.tobytes()
    except NameError:
        pass
    return x

def _num(x, default: float = 0.0) -> float:
    """float(x) that never raises and never returns NaN."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) else v


def shrink_image(data, max_side: int = MAX_IMAGE_SIDE) -> bytes:
    """Downscale/compress an uploaded photo.

    Phone photos are often 5-10 MB each; keeping them at full size makes every
    click slow and can exhaust the server's memory. Raises ValueError when the
    bytes are not a readable image.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) == 0:
        raise ValueError("Imagen vacía o inválida.")
    data = bytes(data)
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            im = ImageOps.exif_transpose(im)
            small_enough = max(im.size) <= max_side
            if small_enough and fmt in {"JPEG", "PNG"} and len(data) <= 600_000:
                return data
            has_alpha = im.mode in {"RGBA", "LA"} or (im.mode == "P" and "transparency" in im.info)
            im.thumbnail((max_side, max_side))
            out = io.BytesIO()
            if has_alpha:
                im.convert("RGBA").save(out, "PNG", optimize=True)
            else:
                im.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
            return out.getvalue()
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"No se pudo leer la imagen: {e}") from e


@st.cache_data(show_spinner=False, max_entries=256)
def thumb_data_url(data: bytes, side: int = THUMB_SIDE) -> str:
    """Tiny preview (data URL) for tables, so full images are not re-sent on every click."""
    try:
        with Image.open(io.BytesIO(bytes(data))) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((side, side))
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=70)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return ""


@st.cache_data(show_spinner=False, ttl=600)
def load_parts():
    with engine.connect() as conn:
        df = pd.read_sql("SELECT * FROM parts_rules", conn)
    df.columns = [c.strip() for c in df.columns]
    # Columns the rest of the app relies on (a fresh table may lack some)
    for c in ("part_id", "description", "qty_formula", "condition_expr"):
        if c not in df.columns:
            df[c] = ""
    for c in ("costo", "venta", "iva", "unit_weight"):
        if c not in df.columns:
            df[c] = 0.0
    return df


def _clear_image_caches():
    get_recent_images.clear()
    get_invoice_images.clear()
    get_db_categories.clear()
def save_invoice_blob(
    customer, ubicacion, P, F, control, door_key, machine, hydraulic_cylinder,
    grand_venta, grand_total, filename, file_bytes
    ) -> int:
     with engine.begin() as conn:
        d = engine.dialect.name
        params = dict(
            customer=customer or "",
            ubicacion=ubicacion or "",
            persons=int(P or 0),
            floors=int(F or 0),
            control_type=control,
            door_type=door_key,
            machine_room=bool(machine),
            hydraulic=bool(hydraulic_cylinder),
            grand_venta=float(str(grand_venta).replace("$","").replace(",","")),
            grand_total=float(str(grand_total).replace("$","").replace(",","")),
            filename=filename,
            file_bytes=file_bytes,
        )
        if d == "postgresql":
            row = conn.execute(
                text("""
                INSERT INTO invoices
                  (customer, ubicacion, persons, floors, control_type, door_type,
                   machine_room, hydraulic, grand_venta, grand_total, filename, file_bytes)
                VALUES
                  (:customer, :ubicacion, :persons, :floors, :control_type, :door_type,
                   :machine_room, :hydraulic, :grand_venta, :grand_total, :filename, :file_bytes)
                RETURNING id
                """),
                params
            ).one()
            return int(row[0])
        else:
            conn.execute(
                text("""
                INSERT INTO invoices
                  (customer, ubicacion, persons, floors, control_type, door_type,
                   machine_room, hydraulic, grand_venta, grand_total, filename, file_bytes)
                VALUES
                  (:customer, :ubicacion, :persons, :floors, :control_type, :door_type,
                   :machine_room, :hydraulic, :grand_venta, :grand_total, :filename, :file_bytes)
                """),
                params
            )
            row = conn.execute(text("SELECT last_insert_rowid()")).one()
            return int(row[0])


def list_invoices(limit=50):
        
        with engine.begin() as conn:
            rows = conn.execute(
                text("""
                SELECT id, created_at, customer, ubicacion, persons, floors,
                    control_type, door_type, machine_room, hydraulic,
                    grand_venta, grand_total, filename
                FROM invoices
                ORDER BY created_at DESC
                LIMIT :limit
                """),
                {"limit": int(limit)}
            ).mappings().all()
        return list(rows)

def fetch_invoice_file(inv_id: int):
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT filename, file_bytes FROM invoices WHERE id = :id"),
            {"id": int(inv_id)}
        ).one_or_none()
    if row is None:
        return None
    fname, fbytes = row
    return fname, _blob(fbytes)

def delete_invoice(inv_id: int):
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM invoices WHERE id = :id"),
                {"id": int(inv_id)}
            )

def save_invoice_images(inv_id: int, imgs: list[dict]):
    rows = [
        dict(
            invoice_id=int(inv_id),
            title=str(i.get("title") or "")[:200],
            description=str(i.get("desc") or "")[:2000],
            category=(str(i.get("category") or "normal").strip() or "normal")[:40],
            image_bytes=bytes(i["bytes"]),
        )
        for i in (imgs or [])
        if isinstance(i.get("bytes"), (bytes, bytearray, memoryview)) and len(i["bytes"]) > 0
    ]
    if not rows:
        return
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO invoice_images (invoice_id, title, description, image_bytes, category)
                VALUES (:invoice_id, :title, :description, :image_bytes, :category)
            """),
            rows,
        )
    _clear_image_caches()


@st.cache_data(show_spinner=False, ttl=3600, max_entries=4)
def get_invoice_images(inv_id: int):
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT id, title, description, category, image_bytes
                FROM invoice_images
                WHERE invoice_id = :id
                ORDER BY id
            """),
            {"id": int(inv_id)}
        ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        d["image_bytes"] = _blob(d.get("image_bytes"))
        if not d["image_bytes"]:
            continue
        d["category"] = d.get("category") or "normal"
        out.append(d)
    return out


@st.cache_data(show_spinner=False, ttl=3600, max_entries=2)
def get_recent_images(limit: int = 24):
    """Library of saved images: metadata + small thumbnail only.

    The full-size bytes are fetched on demand with fetch_image_bytes(), so the
    page does not download every stored photo on each click.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT id, title, description, category, image_bytes
                FROM invoice_images
                ORDER BY id DESC
                LIMIT :limit
            """),
            {"limit": int(limit)},
        ).mappings().all()
    out = []
    for r in rows:
        data = _blob(r.get("image_bytes"))
        if not data:
            continue
        out.append({
            "id": int(r["id"]),
            "title": r.get("title") or "",
            "description": r.get("description") or "",
            "category": r.get("category") or "normal",
            "thumb": thumb_data_url(data),
        })
    return out


def fetch_image_bytes(image_ids) -> dict:
    """Full-size bytes for the given image ids -> {id: bytes}."""
    out = {}
    with engine.connect() as conn:
        for image_id in image_ids:
            row = conn.execute(
                text("SELECT image_bytes FROM invoice_images WHERE id = :id"),
                {"id": int(image_id)},
            ).one_or_none()
            if row is not None and row[0] is not None:
                out[int(image_id)] = _blob(row[0])
    return out


@st.cache_data(show_spinner=False, ttl=600)
def get_db_categories() -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT DISTINCT category FROM invoice_images")).all()
    return sorted({(r[0] or "normal").strip() or "normal" for r in rows})


def delete_invoice_image(image_id: int):
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM invoice_images WHERE id = :id"), {"id": int(image_id)})
    _clear_image_caches()

#cuarto de maquinas la mano de obra cuesta valor adicional de 350|
def parse_money(x):
    """Turn '$1,234.50' / '1234.5' / '' / None into float safely."""
    if x is None:
        return 0.0
    if isinstance(x, (int, float)) and not (isinstance(x, float) and math.isnan(x)):
        return float(x)
    s = str(x).strip()
    if s == "":
        return 0.0
    try:
        # keep digits, dot, minus (ignore $ and commas)
        s = re.sub(r"[^\d.\-]", "", s)
        if s in {"", ".", "-"}:
            return 0.0
        return float(s)
    except Exception:
        return 0.0

def fmt_money(v):
    try:
        return f"${float(v):,.2f}"
    except Exception:
        return "$0.00"
#hidraulico y motor
def save_parts(df: pd.DataFrame):
    with engine.begin() as conn:
        df.to_sql("parts_rules", conn, if_exists="replace", index=False)
    load_parts.clear()

TRUE_LITS  = {"true","verdadero","sí","si","yes","y","1"}
# add "" so empty cells are False
FALSE_LITS = {"false","falso","no","n","0",""}  

def _coerce_bool_like(val):
    if isinstance(val, bool): return val
    if val is None: return False
    s = str(val).strip().lower()
    if s in TRUE_LITS: return True
    if s in FALSE_LITS: return False
    return None

def safe_eval(expr, ctx):
    b = _coerce_bool_like(expr)
    if b is not None:
        return b
    try:
        return eval(str(expr), {"__builtins__": None}, {**ctx, "ceil": ceil})
    except Exception:
        return False
def get_known_categories() -> list[str]:
    """
    Devuelve la lista de secciones conocidas.
    Arranca con ['normal', 'hydraulic'], añade las de sesión y las que existan en BD.
    """
    cats = {"normal", "hydraulic"}  # por defecto
    # de la sesión actual
    for im in st.session_state.get("custom_images", []):
        cats.add((im.get("category") or "normal").strip() or "normal")
    # de la BD (si ya hay imágenes guardadas)
    try:
        cats.update(get_db_categories())
    except Exception:
        pass
    # extras añadidas manualmente por el usuario (sin imágenes aún)
    cats.update(st.session_state.get("image_categories_extra", []))
    return sorted(cats)

def add_new_category(name: str):
    name = (name or "").strip()
    if not name:
        return False, "Escribe un nombre."
    if len(name) > 40:
        return False, "Máximo 40 caracteres."
    cats = set(get_known_categories())
    if name in cats:
        return False, "Ya existe esa sección."
    extra = set(st.session_state.get("image_categories_extra", []))
    extra.add(name)
    st.session_state.image_categories_extra = sorted(extra)
    return True, f"Sección “{name}” creada."

# keep these
# --- capacity steps and targeting ---
# --- Capacity steps (EN 81 / ISO 8100) -------------------------
RATED_STEPS = [250, 320, 450, 630, 800, 1000, 1125, 1275]

def target_capacity_kg(P: int) -> int:
    """Smallest standard capacity ≥ 75 kg per person."""
    demand = 75 * int(P or 0)
    bigger = [s for s in RATED_STEPS if s >= demand]
    return min(bigger) if bigger else max(RATED_STEPS)

# --- Parse capacity from unit_weight / "…kg" text ----------------
def _cap_kg(row):
    v = pd.to_numeric(row.get("unit_weight", None), errors="coerce")
    if pd.isna(v) or float(v) <= 0:
        txt = f"{row.get('weight','')} {row.get('description','')}"
        m = WEIGHT_RE.search(txt)  # e.g. "... 630kg ..."
        v = float(m.group(1)) if m else float('nan')
    return 0.0 if pd.isna(v) else float(v)

def _cap_from_row(r) -> float:
    v = pd.to_numeric(r.get("cap_kg"), errors="coerce")
    if pd.notna(v) and v > 0: return float(v)
    v = pd.to_numeric(r.get("unit_weight"), errors="coerce")
    if pd.notna(v) and v > 0: return float(v)
    m = WEIGHT_RE.search(str(r.get("description","")))
    return float(m.group(1)) if m else 0.0

# --- Branch title helpers ---------------------------------------
def _branch_name(ctx: dict) -> str:
    return ("gearless" if ctx.get("gearless") else "con reductor") + \
           (" — sin cuarto" if not ctx.get("machine_room") else " — con cuarto")

def _header_from_df(df: pd.DataFrame | None, tgt: int, ctx: dict) -> str:
    """Text for the motor expander header."""
    if df is not None and not df.empty:
        r    = df.iloc[0]
        cap  = int(_num(pd.to_numeric(r.get("cap_kg"), errors="coerce"), tgt))
        vta  = _num(pd.to_numeric(r.get("venta"), errors="coerce"))
        desc = (str(r.get("description") or r.get("part_id") or "").strip() or "motor").replace("\n"," ")
        return f"{cap} kg — {desc} — ${vta:,.2f} — {_branch_name(ctx)}"
    return f"Cambiar a Motor para el siguiente peso: ≥ {tgt} kg — {_branch_name(ctx)}"


def _branch_split(parts_df: pd.DataFrame, ctx: dict):
    # 0) Treat blank/NaN condition_expr as True (include by default)
    if "condition_expr" not in parts_df.columns:
        parts_df = parts_df.copy()
        parts_df["condition_expr"] = "True"
    else:
        parts_df = parts_df.copy()
        parts_df["condition_expr"] = (
            parts_df["condition_expr"]
                .astype(str)
                .apply(lambda s: "True" if str(s).strip() in {"", "nan", "None"} else s)
        )
    mask = parts_df["condition_expr"].apply(lambda e: bool(safe_eval(e, ctx))).astype(bool)
    allowed = parts_df[mask].copy()
    allowed["description"] = allowed["description"].fillna("").astype(str)

    # 2) capacity for all rows (list form also works when no row matches)
    allowed["cap_kg"] = [_cap_kg(r) for _, r in allowed.iterrows()]

    # 3) motors = has "motor" and cap > 0, excluding accessories
    is_motor = (
        allowed["description"].str.contains(r"\bmotor\b", case=False, na=False)
        & (allowed["cap_kg"] > 0)
    )
    exclude = allowed["description"].str.contains(BAD_WORDS_RE, na=False)
    is_motor = is_motor & ~exclude

    # (optional) allow prompt_key "motor…" to force inclusion
    if "prompt_key" in allowed.columns:
        is_motor = is_motor | allowed["prompt_key"].astype(str).str.fullmatch(r"motor.*", na=False)

    motors = allowed.loc[is_motor].copy()

    # label used in legacy selectboxes (kept for debugging/consistency)
    def _fmt(r):
        venta = pd.to_numeric(r.get("venta"), errors="coerce")
        costo = pd.to_numeric(r.get("costo"), errors="coerce")
        cap   = pd.to_numeric(r.get("cap_kg"), errors="coerce")
        venta_f = f"${(0.0 if pd.isna(venta) else float(venta)):,.2f}"
        costo_f = f"${(0.0 if pd.isna(costo) else float(costo)):,.2f}"
        cap_i   = int(cap) if pd.notna(cap) and cap > 0 else 0
        pid  = r.get("part_id", "(sin id)")
        desc = str(r.get("description", "")).strip()
        return f"{pid} — {cap_i} kg — {venta_f} VTA / {costo_f} Costo — {desc}"

    motors["__label__"] = [_fmt(r) for _, r in motors.iterrows()]
    return allowed, motors

def get_all_motors(parts_df: pd.DataFrame) -> pd.DataFrame:
    """Every motor in DB (any branch) with cap_kg parsed, accessories excluded."""
    df = parts_df.copy()
    df["description"] = df["description"].fillna("").astype(str)
    df["cap_kg"] = [_cap_kg(r) for _, r in df.iterrows()]
    is_motor = df["description"].str.contains(r"\bmotor\b", case=False, na=False) & (df["cap_kg"] > 0)
    exclude  = df["description"].str.contains(BAD_WORDS_RE, na=False)
    return df.loc[is_motor & ~exclude].copy()

def motor_picker_table(df: pd.DataFrame, key: str, title: str = "Motores"):
    """Let the user tick one motor; return the *full* row from df (all rule columns)."""
    if df is None or df.empty:
        st.subheader(title)
        st.info("No hay motores para mostrar.")
        return None

    # Make a view for display only
    view = df.copy()
    for c in ["part_id", "description", "costo", "venta", "cap_kg"]:
        if c not in view.columns:
            view[c] = np.nan
    for c in ["costo", "venta", "cap_kg"]:
        view[c] = pd.to_numeric(view[c], errors="coerce").fillna(0.0)
    if "__pick__" not in view.columns:
        view.insert(0, "__pick__", False)
    view = view.reset_index(drop=True)

    st.subheader(title)
    edited = st.data_editor(
        view[["__pick__", "part_id", "cap_kg", "costo", "venta", "description"]],
        hide_index=True,
        width="stretch",
        key=f"mot_picker_{key}",
        column_config={
            "__pick__":    st.column_config.CheckboxColumn("Seleccionar", help="Marca uno"),
            "part_id":     st.column_config.TextColumn("Parte", disabled=True),
            "cap_kg":      st.column_config.NumberColumn("Cap. (kg)", disabled=True, format="%.0f"),
            "costo":       st.column_config.NumberColumn("Costo",   disabled=True, format="$%.2f"),
            "venta":       st.column_config.NumberColumn("Venta",   disabled=True, format="$%.2f"),
            "description": st.column_config.TextColumn("Descripción", disabled=True),
        },
    )

    picked = edited.loc[edited["__pick__"] == True]  # noqa: E712
    if len(picked) == 1:
        pid = picked["part_id"].iloc[0]
        # Return the *full* row from the original df so condition_expr/qty_formula/etc. are preserved.
        full = df[df["part_id"] == pid].iloc[[0]].copy()
        # Ensure cap_kg exists for later headers, if needed
        if "cap_kg" not in full.columns:
            full["cap_kg"] = [_cap_kg(r) for _, r in full.iterrows()]
        return full

    return None

def persons_for_capacity(cap_kg: float) -> int:
    try:
        return max(1, int(math.floor(float(cap_kg) / 75.0)))
    except Exception:
        return 1

def _motor_table(df: pd.DataFrame, title: str = "Motores", key: str = "mot_tbl"):
    if df is None or df.empty:
        st.subheader(title)
        st.info("No hay motores para mostrar.")
        return

    view = df.copy()
    view = view.loc[~view["description"].str.contains(BAD_WORDS_RE, na=False)]

    # Ensure we have a usable cap_kg (fallbacks if missing/zero)
    if "cap_kg" not in view.columns:
        view["cap_kg"] = [_cap_from_row(r) for _, r in view.iterrows()]
    else:
        view["cap_kg"] = pd.to_numeric(view["cap_kg"], errors="coerce").fillna(0.0)
        mask_zero = view["cap_kg"] <= 0
        if mask_zero.any():
            view.loc[mask_zero, "cap_kg"] = [_cap_from_row(r) for _, r in view.loc[mask_zero].iterrows()]

    view["costo"] = pd.to_numeric(view.get("costo"), errors="coerce").fillna(0.0)
    view["venta"] = pd.to_numeric(view.get("venta"), errors="coerce").fillna(0.0)

    # NEW: persons the motor fits (≈)
    view["fits_ppl"] = view["cap_kg"].apply(persons_for_capacity)

    view = view.rename(columns={
        "part_id": "Parte",
        "cap_kg": "Cap. (kg)",
        "costo": "Costo",
        "venta": "Venta",
        "description": "Descripción",
        "fits_ppl": "≈ Personas",
    })

    cols = [c for c in ["Parte", "Cap. (kg)", "≈ Personas", "Costo", "Venta", "Descripción"] if c in view.columns]
    st.markdown(f"**{title}**")
    st.dataframe(view[cols], width="stretch", key=key)


def _build_new_motor_row(part_id, desc, cap_kg, venta, costo, ctx):
    iva_unit = float(venta) * 1.15
    cond_bits = [
        "gearless" if ctx.get("gearless") else "(not gearless)",
        "machine_room" if ctx.get("machine_room") else "(not machine_room)",
        "not hydraulic_cylinder",
    ]
    row = {
        "part_id":        part_id,
        "description":    desc,
        "costo":          float(costo),
        "venta":          float(venta),
        "iva":            float(iva_unit),
        "qty_formula":    "1",
        "condition_expr": " and ".join(cond_bits),
        "prompt_key":     "machine_room" if ctx.get("machine_room") else "not machine_room",
        "unit_weight":    float(cap_kg),
        "weight":         f"{int(cap_kg)}kg",
    }
    return row

def compute_lines(ctx, parts_df, cabina_price, shipping_cost, cabina_cost):
    mask = parts_df["condition_expr"].apply(lambda e: bool(safe_eval(e, ctx))).astype(bool)
    rules = parts_df[mask].copy()

    lines, total_iva, total_venta, caps = [], 0.0, 0.0, []

    for _, part in rules.iterrows():
        raw_qty = safe_eval(part.get("qty_formula", 0), ctx)

        # explicit boolean handling (True->1, False->0)
        if isinstance(raw_qty, bool):
            qty = 1 if raw_qty else 0
        else:
            try:
                qty = int(float(raw_qty))
            except Exception:
                qty = 0

        if qty <= 0:
            continue

        # _num: blank / NaN / text cells count as 0 instead of breaking the totals
        iva_up     = _num(part.get("iva"))
        venta_up   = _num(part.get("venta"))
        costo_unit = _num(part.get("costo"))

        total_iva   += qty * iva_up
        total_venta += qty * venta_up

        uw = _num(part.get("unit_weight"))
        m  = WEIGHT_RE.search(str(part.get("description","")))
        if uw == 0.0 and m:
            uw = float(m.group(1))
        if uw > 0:
            caps.append(qty * uw)

        lines.append({
            "Description": str(part.get("description") or ""),
            "Qty": qty,
            "Costo Unitario":  f"${costo_unit:,.2f}",
            "Total Costo":     f"${qty * costo_unit:,.2f}",
            "Unit Price (IVA)": f"${iva_up:,.2f}",
            "Line Total (IVA)": f"${qty * iva_up:,.2f}",
            "Unit Price (VTA)": f"${venta_up:,.2f}",
            "Line Total (VTA)": f"${qty * venta_up:,.2f}",
        })

    if cabina_price > 0:
        total_iva   += cabina_price
        total_venta += cabina_price
        lines.append({
            "Description": "Cabina",
            "Qty": 1,
            "Costo Unitario":  f"${cabina_cost:,.2f}",
            "Total Costo":     f"${cabina_cost:,.2f}",
            "Unit Price (VTA)": f"${cabina_price:,.2f}",
            "Line Total (VTA)": f"${cabina_price:,.2f}",
            "Unit Price (IVA)": f"${cabina_price:,.2f}",
            "Line Total (IVA)": f"${cabina_price:,.2f}",
        })

    if shipping_cost > 0:  # optional: avoid showing a $0 shipping line
        total_iva   += shipping_cost
        total_venta += shipping_cost
        lines.append({
            "Description": "Precio de envío",
            "Qty": 1,
            "Costo Unitario": "$0.00",
            "Total Costo":    "$0.00",
            "Unit Price (VTA)": f"${shipping_cost:,.2f}",
            "Line Total (VTA)": f"${shipping_cost:,.2f}",
            "Unit Price (IVA)": f"${shipping_cost:,.2f}",
            "Line Total (IVA)": f"${shipping_cost:,.2f}",
        })

    capacity = max(caps) if caps else None
    return lines, total_iva, total_venta, capacity



# ── Quote preview / editor ─────────────────────────────────────────────────────
QUOTE_COLS = [
    "Description", "Qty",
    "Costo Unitario", "Total Costo",
    "Unit Price (IVA)", "Line Total (IVA)",
    "Unit Price (VTA)", "Line Total (VTA)",
]
QUOTE_MONEY_COLS = [c for c in QUOTE_COLS if c not in ("Description", "Qty")]


def _lines_signature(lines) -> str:
    return repr([tuple(sorted((str(k), str(v)) for k, v in ln.items())) for ln in lines])


def _quote_frame(lines) -> pd.DataFrame:
    df = pd.DataFrame(lines)
    for col in QUOTE_COLS:
        if col not in df.columns:
            df[col] = None
    return df[QUOTE_COLS].reset_index(drop=True)


def _reset_quote_editor(lines, sig):
    st.session_state["quote_edit_base"] = _quote_frame(lines)
    st.session_state["quote_edit_sig"] = sig
    # new widget key => the editor starts clean from the new base
    st.session_state["quote_edit_gen"] = st.session_state.get("quote_edit_gen", 0) + 1


def _finalize_quote(working_df: pd.DataFrame) -> pd.DataFrame:
    """Clean an (edited) quote table, recompute totals and store it for the Word export."""
    working_df = working_df.copy()
    # Ensure required columns exist (new rows may miss some)
    for col in QUOTE_COLS:
        if col not in working_df.columns:
            working_df[col] = None

    working_df["Description"] = working_df["Description"].apply(
        lambda v: "" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v).strip()
    )
    # Qty → numeric (blanks → 0); money-like fields parsed safely ($, commas, blanks)
    working_df["Qty"] = pd.to_numeric(working_df["Qty"], errors="coerce").fillna(0.0)
    working_df["Unit Price (VTA)"] = working_df["Unit Price (VTA)"].apply(parse_money)
    working_df["Costo Unitario"]   = working_df["Costo Unitario"].apply(parse_money)

    # Drop rows that are completely empty (e.g. a row added by pressing Enter)
    empty = (
        (working_df["Description"] == "") & (working_df["Qty"] == 0)
        & (working_df["Unit Price (VTA)"] == 0) & (working_df["Costo Unitario"] == 0)
    )
    working_df = working_df.loc[~empty].reset_index(drop=True)

    # Recalculate totals
    working_df["Unit Price (IVA)"] = working_df["Unit Price (VTA)"] * 1.15
    working_df["Line Total (VTA)"] = working_df["Qty"] * working_df["Unit Price (VTA)"]
    working_df["Line Total (IVA)"] = working_df["Qty"] * working_df["Unit Price (IVA)"]
    working_df["Total Costo"]      = working_df["Qty"] * working_df["Costo Unitario"]

    st.session_state["total_venta_edited"] = float(working_df["Line Total (VTA)"].round(2).sum())
    st.session_state["total_iva_edited"]   = float(working_df["Line Total (IVA)"].round(2).sum())
    st.session_state["total_costo_edited"] = float(working_df["Total Costo"].round(2).sum())

    # Format as currency for display / export
    for col in QUOTE_MONEY_COLS:
        working_df[col] = working_df[col].apply(fmt_money)
    working_df = working_df[QUOTE_COLS]
    st.session_state["invoice_lines"] = working_df.to_dict("records")
    return working_df


def _show_quote(working_df: pd.DataFrame):
    st.dataframe(
        working_df,
        width="stretch",
        hide_index=True,
        column_config={
            "Description":      "Descripción",
            "Qty":              "Cantidad",
            "Costo Unitario":   "Costo Unitario",
            "Total Costo":      "Total Costo",
            "Unit Price (VTA)": "Precio Unit. (VTA)",
            "Unit Price (IVA)": "Precio Unit. (IVA)",
            "Line Total (VTA)": "Total (VTA)",
            "Line Total (IVA)": "Total (IVA)",
        },
    )
    c1, c2, c3 = st.columns(3)
    c1.metric("Total sin IVA", f"${st.session_state['total_venta_edited']:,.2f}", border=True)
    c2.metric("Total con IVA", f"${st.session_state['total_iva_edited']:,.2f}", border=True)
    c3.metric("Costo total", f"${st.session_state['total_costo_edited']:,.2f}", border=True)


@st.fragment
def _quote_editor():
    """Editable quote table.

    Runs as a fragment: editing a cell refreshes only this table and its totals,
    not the whole page, so the table responds quickly while parts are typed in.
    """
    st.caption("Para añadir una parte usa el botón ＋ que aparece arriba a la derecha de la tabla.")
    df_edit = st.data_editor(
        st.session_state["quote_edit_base"],
        num_rows="dynamic",
        width="stretch",
        hide_index=True,
        key=f"quote_editor_{st.session_state.get('quote_edit_gen', 0)}",
        column_config={
            "Description":      st.column_config.TextColumn("Descripción", disabled=False),
            "Qty":              st.column_config.NumberColumn("Cantidad",),
            "Costo Unitario":   st.column_config.TextColumn("Costo Unitario", disabled=False),
            "Total Costo":      st.column_config.TextColumn("Total Costo", disabled=True),
            "Unit Price (VTA)": st.column_config.TextColumn("Precio Unit. (VTA)"),
            "Unit Price (IVA)": st.column_config.TextColumn("Precio Unit. (IVA)", disabled=True),
            "Line Total (VTA)": st.column_config.TextColumn("Total (VTA)", disabled=True),
            "Line Total (IVA)": st.column_config.TextColumn("Total (IVA)", disabled=True),
        },
    )
    _show_quote(_finalize_quote(df_edit))


# ── Streamlit UI ───────────────────────────────────────────────────────────────
st.set_page_config(page_title="Elevator Invoice", page_icon=(LOGO_PATH if os.path.exists(LOGO_PATH) else None), layout="wide")

# ---- Session defaults (run once, safe across reruns) ----
st.session_state.setdefault("show_preview", False)
st.session_state.setdefault("custom_images", [])  # list of {"title","desc","bytes"}
# Drop any entry without real image data so one bad row cannot break the page
st.session_state.custom_images = [
    im for im in (st.session_state.custom_images or [])
    if isinstance(im, dict) and isinstance(im.get("bytes"), (bytes, bytearray)) and len(im["bytes"]) > 0
]

# --- Look and feel (Profe Rank style: Inter, slate greys, blue accent, white cards) ---
# Colours, font and corner radius live in .streamlit/config.toml; style.css adds the rest.
@st.cache_data(show_spinner=False)
def _css() -> str:
    try:
        with open(os.path.join(HERE, "style.css"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""

st.markdown(f"<style>{_css()}</style>", unsafe_allow_html=True)


@st.cache_data(show_spinner=False)
def _logo_png(path, height: int = 120) -> bytes:
    """Logo for the top bar: empty margins trimmed, scaled down once.

    The original file is ~350 KB and used to be re-encoded and re-sent on every click.
    """
    try:
        with Image.open(path) as im:
            im = im.convert("RGBA")
            box = im.getchannel("A").getbbox()
            if box:
                im = im.crop(box)
            if im.height > height:
                im = im.resize((max(1, round(im.width * height / im.height)), height), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "PNG", optimize=True)
            return out.getvalue()
    except Exception:
        with open(path, "rb") as f:
            return f.read()


def page_title(title: str, subtitle: str = ""):
    """Heading at the top of a tab, with one line of grey help text under it."""
    st.header(title, anchor=False)
    if subtitle:
        st.caption(subtitle)


def card(key: str, title: str = "", subtitle: str = ""):
    """White rounded box that groups one step of the page (styled in style.css)."""
    box = st.container(border=True, key=f"card_{key}")
    if title:
        box.subheader(title, anchor=False)
    if subtitle:
        box.caption(subtitle)
    return box


# --- Top bar: company logo (nothing is shown if the logo file is missing) ---
if os.path.exists(LOGO_PATH):
    st.logo(_logo_png(LOGO_PATH), size="large")


# --- Simple password gate ---
REQUIRED_PW = os.getenv("APP_PASSWORD", "")
tab_gen, tab_arch, tab_admin = st.tabs([
    ":material/receipt_long: Generar factura",
    ":material/folder_open: Archivo",
    ":material/settings: Admin",
])
# ── Admin: edit costo/venta ─────────────────────────────────────────────────────
with tab_admin:
    page_title("Administración", "Precios de las partes y carga de datos desde Excel.")

    # --- Admin login just for this tab ---
    can_show_admin = True
    if REQUIRED_PW:  # only gate if a password is set
        authed = st.session_state.get("authed_admin", False)
        if not authed:
            # small inline login (no st.stop so the rest of the app keeps running)
            with card("admin_login", "Acceso"):
                pw = st.text_input("Password de admin", type="password", key="admin_pw")
                if st.button("Entrar", type="primary", key="admin_login_btn"):
                    st.session_state.authed_admin = (pw == REQUIRED_PW)
                    if not st.session_state.authed_admin:
                        st.error("Password incorrecto")
                    else:
                        st.rerun()
                else:
                    st.info("Ingresa el password para ver esta sección.")
            authed = st.session_state.get("authed_admin", False)
        can_show_admin = authed

    if can_show_admin:
        # --- Price editor ---
        with card("admin_prices", "Precios", "Edita el costo y la venta de cada parte."):
            edit_mode = st.checkbox("Editar precios (costo / venta)", value=False)
            if edit_mode:
                parts_df = load_parts()
                edited = st.data_editor(
                    parts_df[["part_id", "description", "costo", "venta"]],
                    num_rows="fixed",
                    width="stretch",
                    key="price_editor",
                    disabled=["part_id", "description"],
                )
                if st.button("Guardar cambios", type="primary", icon=":material/save:", key="save_prices"):
                    try:
                        full = parts_df.copy()
                        new_costo = pd.to_numeric(edited["costo"], errors="coerce")
                        new_venta = pd.to_numeric(edited["venta"], errors="coerce")
                        # rows are in the same order as parts_df (fixed rows); blank cells keep the old value
                        full["costo"] = new_costo.where(new_costo.notna(), full["costo"]).to_numpy()
                        old_venta = pd.to_numeric(full["venta"], errors="coerce")
                        venta = new_venta.where(new_venta.notna(), old_venta)
                        changed = (venta != old_venta).to_numpy()
                        full["venta"] = venta.to_numpy()
                        # keep the IVA price in step with the edited sale price (venta × 1.15)
                        if "iva" in full.columns:
                            full.loc[changed, "iva"] = full.loc[changed, "venta"] * 1.15
                        save_parts(full)
                        st.success("Precios actualizados.")
                    except Exception as e:
                        st.error(f"❌ No se pudieron guardar los precios: {e}")

        # --- One-click ETL: Elevators.xlsx -> DB ---
        with card(
            "admin_etl",
            "Cargar Excel a la base de datos",
            "Ejecuta el ETL para poblar/actualizar la tabla `parts_rules` desde *Elevators.xlsx*."
            " Usa `DATABASE_URL` si está definido; de lo contrario, SQLite local.",
        ):
            if st.button("Cargar ahora", icon=":material/upload:", key="run_etl"):
                try:
                    etl.load_excel_to_db()
                    load_parts.clear()
                    st.success("✅ Carga completada. Tabla `parts_rules` actualizada.")
                except Exception as e:
                    st.error(f"❌ Error cargando datos: {e}")

# — Inputs —
with tab_gen:
    page_title(
        "Nueva cotización",
        "Completa los datos del equipo, revisa la cotización y genera el documento en Word.",
    )

    # ===== Cliente / Fecha / Ubicación =====
    with card("cliente", "Datos del cliente"):
        c1, c2 = st.columns([2, 1])
        with c1:
            customer = st.text_input("Cliente")
        with c2:
            date_str = st.text_input("Fecha", pd.Timestamp("today").strftime("%d/%m/%Y"))
        ubicacion = st.text_input("Ubicación")

    # ===== Personas / Paradas / Control / Tracción / Puertas / Cuarto de máquinas =====
    equipo_card = card("equipo", "Equipo")
    with equipo_card:
        cP, cF, col_ctrl, col_trac = st.columns(4)
        col_door, col_room, col_hyd = st.columns([2, 1, 1])

        with cP:
            P = st.number_input("Número de personas", 1, 17, 1)
        with cF:
            F = st.number_input("Número de paradas", 1, 50, 1)

        with col_ctrl:
            # Control type (Monarch/Heytech)
            control = st.radio("Tipo de control", ("Monarch", "Heytech"), horizontal=True)

            # Encoder selector ONLY when Heytech, as a compact dropdown
            if control == "Heytech":
                enc_choice = st.selectbox(
                    "Encoder (Heytech)",                # short label
                    ["Sin encoder", "Con encoder"],     # dropdown saves space
                    index=0,
                )
                encoder = (enc_choice == "Con encoder")
            else:
                encoder = False

        with col_door:
            # --- Doors ---
            door_opt = st.radio(
                "Puertas",
                ("manuales", "automáticas", "sin puertas"),
                horizontal=True
            )

            DOOR_KEY = {
                "manuales": "manuales",
                "automáticas": "automaticas",   # NOTE: no accent in the key used in rules
                "sin puertas": "sin_puertas",
            }
            door_key = DOOR_KEY[door_opt]
            door_text = "Sin puertas" if door_key == "sin_puertas" else f"Puertas {door_opt}"

        with col_room:
            machine = st.radio("¿Con cuarto de máquinas?", ("Sí", "No"), horizontal=True) == "Sí"

        # Cilindro hidráulico (solo si P ≤ 3 y F ≤ 3)
        with col_hyd:
            if P <= 3 and F <= 3:
                hydraulic_cylinder = st.radio(
                    "¿Incluir cilindro hidráulico BTD-55?", ("Sí", "No"), horizontal=True) == "Sí"
            else:
                hydraulic_cylinder = False
        #remove this stray branch that sets an unused variable:
        if not hydraulic_cylinder and P == 3 and F <= 3:
            machine_room = True

        with col_trac:
            traction = st.radio("Tipo de tracción", ("Gearless", "Con reductor"), horizontal=True)
            gearless = (traction == "Gearless")

    # Precios: Envío / Cabina (venta) / Costo Cabina
    with card("precios", "Precios"):
        cShip, cCab, cCost = st.columns(3)
        with cShip:
            precio_envio = st.number_input("Precio de envío (USD)", min_value=0.0, value=0.0, step=1.0, format="%.2f")
        with cCab:
            cabina = st.number_input("Cabina (venta unitaria)", 0.0, step=0.01, format="%.2f")
        with cCost:
            costo_cabina = st.number_input("Costo de cabina (costo unitario)", 0.0, step=0.01, format="%.2f")


    # ---- Context for rules -------------------------------------------------------
    ctx = {
        "P": P, "F": F,
        "machine_room": machine,
        "door_type": door_key,
        "control_type": control,
        "encoder": encoder,
        "hydraulic_cylinder": hydraulic_cylinder,
        "gearless": gearless,
    }

    # Always have ctx2 available (even when hydraulic)
    ctx2 = {
    **ctx,
    "chosen_motor_pid": "",
    "chosen_motor_cap": 0.0,
    "motor_group": "",
    "is_double_drum": False,
    }

    

    # ---- Branch + motors ---------------------------------------------------------
    parts_df_full = load_parts()
    if parts_df_full.empty:
        st.warning("No hay partes cargadas en la base de datos. Ve a Admin → «Cargar Excel a la base de datos».")
    allowed, motors    = _branch_split(parts_df_full, ctx)   # rows valid for THIS branch
    motors_all         = get_all_motors(parts_df_full)       # all motors in DB (any branch)
    tgt                = target_capacity_kg(P)

     # -------------------------------------------------------------------------------
    # ---- After ctx / allowed / motors / tgt are computed -------------------------

    def _motor_ctx_key(ctx: dict, tgt: int) -> str:
        """Minimal signature of what determines motor eligibility/target."""
        return "|".join([
            "G1" if ctx.get("gearless") else "G0",
            "R1" if ctx.get("machine_room") else "R0",
            "H1" if ctx.get("hydraulic_cylinder") else "H0",
            ctx.get("door_type", ""),
            ctx.get("control_type", ""),
            "E1" if ctx.get("encoder") else "E0",
            f"T{int(tgt)}",
        ])


    def _tags_for_motor_row(r: pd.Series) -> dict:
        pid  = str(r.get("part_id",""))
        desc = (r.get("description") or "").lower()
        group = MOTOR_GROUPS.get(pid, "")
        is_double = ("doble" in desc and "tambor" in desc) or group.startswith("double_drum")
        return {
            "chosen_motor_pid": pid,
            "chosen_motor_cap": _cap_from_row(r),
            "motor_group": group,              # e.g., "double_drum_990"
            "is_double_drum": bool(is_double),
        }

    def _is_chosen_motor_valid(chosen_df: pd.DataFrame | None,
                            allowed_df: pd.DataFrame,
                            tgt: int) -> bool:
        if chosen_df is None or chosen_df.empty:
            return False
        r = chosen_df.iloc[0]
        pid = str(r.get("part_id", ""))
        cap = _cap_from_row(r)
        # must still exist in this branch and meet capacity
        allowed_ids = set(allowed_df["part_id"].astype(str))
        return (pid in allowed_ids) and (cap >= float(tgt))

    # 1) Reset manual choice if the context key changed (persons, floors, etc.)
    new_key = _motor_ctx_key(ctx, tgt)
    old_key = st.session_state.get("motor_ctx_key")
    if old_key != new_key:
        st.session_state["chosen_motor_df"] = None
    st.session_state["motor_ctx_key"] = new_key

    # 2) If a prior manual pick is no longer valid for this branch/target, drop it
    chosen_motor_df = st.session_state.get("chosen_motor_df")
    if not _is_chosen_motor_valid(chosen_motor_df, allowed, tgt):
        st.session_state["chosen_motor_df"] = None
        chosen_motor_df = None


    # -------------------------------------------------------------------------------

    # keep a persisted pick across reruns

    if hydraulic_cylinder:
                # Cylinder selected => do not inject a motor; still allow browsing all motors
                with equipo_card.expander("Cilindro hidráulico seleccionado — no se requiere motor",
                                          expanded=False, icon=":material/settings:"):
                    with st.expander("Ver todos los motores (todas las ramas)", expanded=False, icon=":material/search:"):
                        _motor_table(motors_all, title="Todos los motores (todas las ramas)", key="tbl_all_motors_h")
                parts_df = allowed.copy()
                st.session_state["chosen_motor_df"] = None
    else:
            # Eligible motors (>= target), smallest first
            cap_num  = pd.to_numeric(motors["cap_kg"], errors="coerce").fillna(0.0)
            min_required = 75 * int(P or 0)  # raw demand (kg)
            cap_num  = pd.to_numeric(motors["cap_kg"], errors="coerce").fillna(0.0)
            eligible = motors.loc[cap_num >= min_required] \
                            .sort_values(["cap_kg", "costo", "venta"], na_position="last")
            auto_choice_df = eligible.iloc[[0]] if not eligible.empty else None

            # Persisted manual choice (full-row df) if any
            chosen_motor_df = st.session_state.get("chosen_motor_df")

            # The motor *currently* in effect: manual pick beats auto; else None
            active_motor_df = (
                chosen_motor_df if (chosen_motor_df is not None and not chosen_motor_df.empty)
                else auto_choice_df
            )

            cap_active = _cap_from_row(active_motor_df.iloc[0]) if (active_motor_df is not None and not active_motor_df.empty) else 0.0
            fits_ppl  = persons_for_capacity(cap_active)

            title = _header_from_df(active_motor_df, tgt, ctx)
            if 0 < cap_active < float(tgt):
                title += f" — ⚠️ fuera de estándar ({int(cap_active)} kg < {int(tgt)} kg, ≈{fits_ppl} personas)"
            with equipo_card.expander(f"{title} — cambiar si quieres", expanded=False, icon=":material/settings:"):
                manual_pick = st.checkbox(
                    "Elegir motor manualmente",
                    value=False,
                    key=f"pick_motor_manually_{ctx.get('gearless')}_{ctx.get('machine_room')}"
                )

                if manual_pick:
                    picked = motor_picker_table(
                        eligible if not eligible.empty else motors,  # pass dataframe that has full rule columns
                        key=f"eligible_{ctx.get('gearless')}_{ctx.get('machine_room')}",
                        title=f"Motores que cumplen ≥ {tgt} kg" if not eligible.empty else "Motores de esta rama"
                    )
                    if picked is not None:
                        st.session_state["chosen_motor_df"] = picked  # persist immediately
                        active_motor_df = picked

                with st.expander("Ver todos los motores (todas las ramas)", expanded=False, icon=":material/search:"):
                    _motor_table(motors_all, title="Todos los motores (todas las ramas)", key="tbl_all_motors")

                with st.expander("Agregar motor nuevo", expanded=False, icon=":material/add:"):
                    with st.form("add_custom_motor"):
                        new_desc  = st.text_input("Descripción", value="MOTOR CUSTOM", key="nm_desc")
                        new_cap   = st.number_input("Capacidad (kg)", min_value=200, max_value=2000,
                                                    step=10, value=int(tgt), key="nm_cap")
                        new_venta = st.number_input("Precio unitario (VTA)", min_value=0.0, step=10.0, key="nm_vta")
                        new_costo = st.number_input("Costo unitario",      min_value=0.0, step=10.0, key="nm_cost")
                        persist   = st.checkbox("Guardar en la base de datos para futuras cotizaciones",
                                                value=False, key="nm_persist")
                        add_ok    = st.form_submit_button("Añadir motor")

                    if add_ok:
                        part_id = f"MOTOR_USER_{pd.Timestamp('now').strftime('%Y%m%d_%H%M%S')}"
                        new_df  = pd.DataFrame([_build_new_motor_row(part_id, new_desc, new_cap, new_venta, new_costo, ctx)])
                        # Use it now + remember it
                        st.session_state["chosen_motor_df"] = new_df.copy()
                        active_motor_df = new_df.copy()
                        # Also make sure it’s available in allowed for this run
                        allowed = pd.concat([allowed, new_df], ignore_index=True)
                        if persist:
                            try:
                                current = load_parts()
                                save_parts(pd.concat([current, new_df], ignore_index=True))
                                st.success(f"Guardado en BD como {part_id}.")
                            except Exception as e:
                                st.error(f"❌ No se pudo guardar el motor: {e}")

            # Build final parts_df with exactly ONE motor row (active or none)
            # --- Augment ctx with selected-motor tags, then re-split rules -----------------
            ctx2 = {**ctx}
            if active_motor_df is not None and not active_motor_df.empty:
                ctx2.update(_tags_for_motor_row(active_motor_df.iloc[0]))

            # IMPORTANT: re-run branch split with the augmented ctx so bundle parts can key off motor
            allowed2, _ = _branch_split(parts_df_full, ctx2)

            # Keep exactly one motor line: the selected/auto motor
            is_motor_allowed2 = allowed2["description"].str.contains(r"\bmotor\b", case=False, na=False)
            if active_motor_df is not None and not active_motor_df.empty:
                parts_df = pd.concat([allowed2[~is_motor_allowed2], active_motor_df], ignore_index=True)
            else:
                parts_df = allowed2.copy()

        

        # -------------------------------------------------------------------------------

    cot_card = card("cotizacion", "Cotización")
    shipping = precio_envio

    # 1) Unpack both totals
    lines, total_iva, total_venta, cap = compute_lines(ctx2, parts_df, cabina, shipping, costo_cabina)
    col_prev, col_edit = cot_card.columns([1, 3], vertical_alignment="center")
    if col_prev.button("Previsualizar cotización", icon=":material/visibility:", width="stretch"):
        st.session_state.show_preview = not st.session_state.show_preview

    # Toggle for enabling the editable grid
    edit_preview = col_edit.checkbox(
        "Habilitar edición de la tabla de cotización",
        value=False,
        key="edit_preview_toggle"
    )

    lines_sig = _lines_signature(lines)
    with cot_card:
        if edit_preview:
            # The editable table works on a frozen copy of the quote. Rebuilding it on
            # every change elsewhere on the page used to throw away the added parts.
            if "quote_edit_base" not in st.session_state:
                _reset_quote_editor(lines, lines_sig)

            if st.session_state.get("quote_edit_sig") != lines_sig:
                st.warning(
                    "Cambiaste datos del ascensor después de empezar a editar. "
                    "La tabla conserva tus cambios y partes añadidas, pero no incluye lo nuevo."
                )
                if st.button("Recalcular tabla (descarta tus ediciones)",
                             icon=":material/refresh:", key="quote_edit_reset"):
                    _reset_quote_editor(lines, lines_sig)
                    st.rerun()
            _quote_editor()
        else:
            for k in ("quote_edit_base", "quote_edit_sig"):
                st.session_state.pop(k, None)
            if st.session_state.show_preview:
                _show_quote(_finalize_quote(pd.DataFrame(lines)))
            else:
                # Nothing on screen: export the freshly computed quote, never an old preview
                for k in ("invoice_lines", "total_venta_edited", "total_iva_edited", "total_costo_edited"):
                    st.session_state.pop(k, None)
        # Only show this when NOT hydraulic

    img_card = card("imagenes", "Imágenes y especificaciones")
    with img_card.expander("Agregar imágenes", icon=":material/add_photo_alternate:"):
        st.caption("Sube hasta 4 imágenes. Puedes renombrarlas antes de guardar.")

        # NEW: selector for type; default follows current equipment
        default_cat = "hydraulic" if hydraulic_cylinder else "normal"
        cat_label = {"normal":"Normales", "hydraulic":"Hidráulicas"}
        upload_cat = st.selectbox(
            "Tipo de estas imágenes",
            options=["normal", "hydraulic"],
            index=0 if default_cat=="normal" else 1,
            format_func=lambda v: cat_label[v],
            help="Este tipo se guardará con todas las imágenes que subas aquí."
        )

        up = st.file_uploader("Imágenes", type=["png","jpg","jpeg"], accept_multiple_files=True)

        if up:
            # Shrink each photo once per upload (kept across clicks), not on every rerun
            cache = st.session_state.setdefault("_upload_cache", {})
            live_keys, new_rows, new_bytes = set(), [], []
            for f in up:
                fkey = getattr(f, "file_id", None) or f"{f.name}:{f.size}"
                live_keys.add(fkey)
                if fkey not in cache:
                    try:
                        cache[fkey] = shrink_image(f.getvalue())
                    except ValueError as e:
                        cache[fkey] = None
                        st.warning(f"«{f.name}» no se pudo leer como imagen y se omitió. ({e})")
                data = cache[fkey]
                if data is None:
                    continue
                new_bytes.append(data)
                new_rows.append({
                    "preview": thumb_data_url(data),
                    "title": os.path.splitext(f.name)[0],
                    "desc": "",
                    "category": upload_cat,
                })
            for k in list(cache):
                if k not in live_keys:
                    del cache[k]

            if new_rows:
                df_new = st.data_editor(
                    pd.DataFrame(new_rows),
                    num_rows="fixed",
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "preview":  st.column_config.ImageColumn("Imagen", width="small"),
                        "title":    st.column_config.TextColumn("Título"),
                        "desc":     st.column_config.TextColumn("Descripción"),
                        # allow per-row change
                        "category": st.column_config.SelectboxColumn("Tipo", options=["normal","hydraulic"],
                                                                    required=True, help="normal / hidráulicas"),
                    },
                )

                if st.button("Guardar nuevas imágenes", type="primary"):
                    current = list(st.session_state.get("custom_images", []))
                    for pos, (_, r) in enumerate(df_new.iterrows()):
                        current.append({
                            "id": str(uuid4()),
                            "bytes": new_bytes[pos],
                            "title": str(r.get("title") or ""),
                            "desc":  str(r.get("desc") or ""),
                            "category": r.get("category") or "normal",
                        })
                    if len(current) > 4:
                        st.warning("Solo se usan 4 imágenes por factura; las demás no se añadieron.")
                    st.session_state.custom_images = current[:4]
                    st.success(f"Guardadas. Ahora tienes {len(st.session_state.custom_images)} imagen(es).")

        # Edit current images (now includes category)
        current = st.session_state.get("custom_images", [])
        if current:
            st.markdown("#### Imágenes de esta factura")
            by_id = {c["id"]: c for c in current}
            df_cur = pd.DataFrame([
                {
                    "preview":  thumb_data_url(c["bytes"]),
                    "title":    c.get("title", ""),
                    "desc":     c.get("desc", ""),
                    "category": c.get("category") or "normal",
                    "id":       c["id"],
                    "remove":   False,
                }
                for c in current
            ])

            df_cur = st.data_editor(
                df_cur,
                width="stretch",
                hide_index=True,
                num_rows="fixed",
                column_config={
                    "preview":  st.column_config.ImageColumn("Imagen", width="small"),
                    "title":    st.column_config.TextColumn("Título"),
                    "desc":     st.column_config.TextColumn("Descripción"),
                    "category": st.column_config.SelectboxColumn("Tipo", options=["normal","hydraulic"]),
                    "id":       st.column_config.TextColumn("ID", disabled=True),
                    "remove":   st.column_config.CheckboxColumn("Eliminar"),
                },
            )

            col_a, col_b = st.columns(2)
            with col_a:
                if st.button("Aplicar cambios a nombres/descripciones/tipo"):
                    new_list = []
                    for _, r in df_cur.iterrows():
                        if bool(r.get("remove", False)) or r["id"] not in by_id:
                            continue
                        new_list.append({
                            "id":    r["id"],
                            "bytes": by_id[r["id"]]["bytes"],
                            "title": str(r.get("title") or ""),
                            "desc":  str(r.get("desc") or ""),
                            "category": r.get("category") or "normal",
                        })
                    st.session_state.custom_images = new_list
                    st.success("Cambios aplicados.")
            with col_b:
                if st.button("Vaciar imágenes de esta factura"):
                    st.session_state.custom_images = []
                    st.success("Se eliminaron todas las imágenes de esta factura.")

        # === Biblioteca de imágenes guardadas (con filtro de tipo) ===
        st.markdown("#### Usar imágenes guardadas anteriormente")

        # === NUEVO: crear secciones desde aquí ===
        with st.expander("Administrar secciones", icon=":material/folder_open:"):
            new_cat = st.text_input("Nueva sección (ej. 'Obra civil', 'Puertas')", key="new_cat_input")
            col_add, col_tip = st.columns([1,3])
            with col_add:
                if st.button("Añadir sección", icon=":material/add:", key="btn_add_cat"):
                    ok, msg = add_new_category(new_cat)
                    (st.success if ok else st.warning)(msg)

            with col_tip:
                st.caption("Las secciones aparecen en el filtro, en el cargador y en la columna **Tipo**.")

        # Lista de opciones (dinámicas)
        all_cats = get_known_categories()
        filtro = st.selectbox(
            "Filtrar por tipo",
            options=["all"] + all_cats,
            index=0,
            format_func=lambda v: {"all":"Todas","normal":"Normales","hydraulic":"Hidráulicas"}.get(v, v)
        )

        try:
            prev_imgs = get_recent_images(limit=24)
        except Exception as e:
            prev_imgs = []
            st.warning(f"No se pudo leer la biblioteca de imágenes: {e}")
        if not prev_imgs:
            st.info("No hay imágenes guardadas todavía.")
        else:
            rows_prev = []
            for im in prev_imgs:
                cat = (im.get("category") or "normal")
                if filtro != "all" and cat != filtro:
                    continue
                rows_prev.append({
                    "use": False,
                    "id": im["id"],
                    "img": im["thumb"],
                    "title": (im.get("title") or ""),
                    "desc":  (im.get("description") or ""),
                    "category": cat,
                })

            if rows_prev:
                df_prev = pd.DataFrame(rows_prev)
                df_prev = st.data_editor(
                    df_prev,
                    width="stretch",
                    hide_index=True,
                    num_rows="fixed",
                    column_config={
                        "use":      st.column_config.CheckboxColumn("Usar"),
                        "img":      st.column_config.ImageColumn("Imagen", width="small"),
                        "title":    st.column_config.TextColumn("Título", disabled=True),
                        "desc":     st.column_config.TextColumn("Descripción", disabled=True),
                        "category": st.column_config.TextColumn("Tipo", disabled=True),
                        "id":       st.column_config.NumberColumn("ID", disabled=True),
                    },
                )
                if st.button("Añadir seleccionadas a esta factura", icon=":material/add:"):
                    selected = df_prev[df_prev["use"].fillna(False).astype(bool)].to_dict("records")
                    if not selected:
                        st.info("No hay imágenes seleccionadas.")
                    else:
                        try:
                            full_bytes = fetch_image_bytes([r["id"] for r in selected])
                        except Exception as e:
                            full_bytes = {}
                            st.error(f"❌ No se pudieron leer las imágenes: {e}")
                        cur = list(st.session_state.get("custom_images", []))
                        for r in selected:
                            data = full_bytes.get(int(r["id"]))
                            if not data:
                                continue
                            try:
                                data = shrink_image(data)   # older photos were stored full-size
                            except ValueError:
                                continue
                            cur.append({
                                "id":    str(uuid4()),
                                "bytes": data,
                                "title": r["title"],
                                "desc":  r["desc"],
                                "category": r.get("category") or "normal",
                            })
                        if len(cur) > 4:
                            st.warning("Solo se usan 4 imágenes por factura; las demás no se añadieron.")
                        st.session_state.custom_images = cur[:4]
                        st.success("Imágenes añadidas a la factura.")



    # ---- Specs: shown but NOT saved anywhere (different for hidráulico vs tracción) ----
    with img_card.expander("Especificaciones (se incluyen siempre en el Word; no se guardan en la base de datos)",
                           icon=":material/straighten:"):
            if hydraulic_cylinder:
                # HIDRÁULICO
                st.text_input("Tamaño de la plataforma interna (mm)", "", key="spec_plataforma_interna")
                st.text_input("Altura de la cabina (mm)",              "", key="spec_altura_cabina_h")
                st.text_input("Tamaño del ducto (mm)",                 "", key="spec_tamano_ducto_h")
                st.text_input("Puerta de cabina",                      "", key="spec_puerta_cabina_h")
            else:
                # TRACCIÓN
                c1, c2 = st.columns(2)
                with c1:
                    st.text_input("Dimensiones del ducto: Ancho (mm)",        "", key="spec_ducto_ancho")
                    st.text_input("Dimensiones de cabina: Ancho (mm)",         "", key="spec_cab_ancho")
                    st.text_input("Sobre recorrido (mm)",                       "", key="spec_sobre_recorrido")
                with c2:
                    st.text_input("Dimensiones del ducto: Fondo (mm)",         "", key="spec_ducto_fondo")
                    st.text_input("Dimensiones de cabina: Fondo (mm)",         "", key="spec_cab_fondo")
                    st.text_input("Dimensiones de cabina: Altura libre (mm)",  "", key="spec_cab_altura")
                st.text_input("Dimensión del pozo (mm)", "", key="spec_pozo_dim")

    # ---- Preview current custom images ----
    imgs = st.session_state.get("custom_images", [])
    if imgs:
            img_card.markdown("**Vista previa (máx. 4):**")
            cols = img_card.columns(4)
            for i, img in enumerate(imgs[:4]):
                with cols[i]:
                    try:
                        st.image(img["bytes"], width="stretch")
                    except Exception:
                        st.caption("⚠️ Imagen dañada")
                    if img.get("title"):
                        st.caption(f"**{img['title']}** – {img.get('desc','')}".strip(" –"))




        
    # BEFORE "📝 Generar Invoice" button, or inside its block right before building images_info:

    imgs_all = st.session_state.get("custom_images") or []
    imgs_h = [i for i in imgs_all if (i.get("category") or "normal") == "hydraulic"]
    imgs_n = [i for i in imgs_all if (i.get("category") or "normal") == "normal"]

    choice_default = "auto"
    doc_card = card("documento", "Documento Word")
    img_set_choice = doc_card.selectbox(
        "Conjunto de imágenes a usar en el Word",
        options=["auto","hydraulic","normal","both"],
        index=0,
        format_func=lambda v: {
            "auto":"Auto (según equipo)",
            "hydraulic":"Solo hidráulicas",
            "normal":"Solo normales",
            "both":"Ambos (hidráulicas y normales)",
        }[v],
        help="Auto: si es hidráulico usa hidráulicas; si no, usa normales."
    )

    def _pick_images_for_export():
        if img_set_choice == "hydraulic":
            return imgs_h
        if img_set_choice == "normal":
            return imgs_n
        if img_set_choice == "both":
            # hydraulic first, then normal; cap at 4 total
            return (imgs_h + imgs_n)[:4]
        # auto
        base = imgs_h if hydraulic_cylinder else imgs_n
        if base:
            return base[:4]
        # fallback if the preferred set is empty
        alt = imgs_n if hydraulic_cylinder else imgs_h
        return alt[:4]

    images_to_use = _pick_images_for_export()

    # WORD-DOC BUTTON
    DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    include_civil = doc_card.checkbox("Incluir tabla de Trabajos de Obra Civil", value=False)
    save_copy = doc_card.checkbox("Guardar copia en el archivo (base de datos)", value=True, key="save_archive_ck")

    if doc_card.button("Generar Invoice en Word", type="primary", icon=":material/description:"):
        is_hydraulic = bool(hydraulic_cylinder)
        # --- Images: required for BOTH modes (no defaults) ---
        usable = [ci for ci in images_to_use
                  if isinstance(ci.get("bytes"), (bytes, bytearray)) and len(ci["bytes"]) > 0]
        if not usable:
            doc_card.error("Agrega al menos 1 imagen del conjunto seleccionado antes de generar.")
        else:
            try:
                tpl = DocxTemplate(TEMPLATE_HYDRAULIC if is_hydraulic else TEMPLATE_TRACTION)

                images_info = []
                for ci in usable:
                    inline = InlineImage(tpl, io.BytesIO(ci["bytes"]), width=Mm(50))
                    caption = str(ci.get("title") or "").strip()
                    if ci.get("desc"):
                        caption = (caption + " — " + str(ci["desc"]).strip()).strip(" —")
                    images_info.append({"image": inline, "text": caption})

                grand_total_num = _num(st.session_state.get("total_iva_edited", total_iva))
                grand_venta_num = _num(st.session_state.get("total_venta_edited", total_venta))

                # --- Build context (specs always included; obra civil separate) ---
                context = {
                    "date": date_str,
                    "customer_name": customer,
                    "floors": F,
                    "persons": P,
                    "door_text": door_text,
                    "machine_room_text": "Con cuarto de máquinas" if machine else "Sin cuarto de máquinas",
                    "encoder_text": "Con encoder" if encoder else "No encoder",
                    "capacity": f"{cap:.0f} kg" if cap else "n/a",  # 'cap' from compute_lines()
                    "ubicacion": ubicacion,
                    "shipping_cost": f"${precio_envio:,.2f}",
                    "lines": st.session_state.get("invoice_lines", lines),
                    "grand_total": f"${grand_total_num:,.2f}",
                    "grand_venta": f"${grand_venta_num:,.2f}",
                    "images": images_info,
                    "include_civil": include_civil,    # obra civil stays independent
                    "is_hydraulic": is_hydraulic,      # handy for template conditionals
                }

                # Always include specs in the document (not saved to DB)
                if is_hydraulic:
                    context.update({
                        "plataforma_interna": st.session_state.get("spec_plataforma_interna", ""),
                        "altura_cabina":      st.session_state.get("spec_altura_cabina_h", ""),
                        "tamano_ducto":       st.session_state.get("spec_tamano_ducto_h", ""),
                        "puerta_cabina":      st.session_state.get("spec_puerta_cabina_h", ""),
                    })
                else:
                    context.update({
                        "ducto_ancho":     st.session_state.get("spec_ducto_ancho", ""),
                        "ducto_fondo":     st.session_state.get("spec_ducto_fondo", ""),
                        "cab_ancho":       st.session_state.get("spec_cab_ancho", ""),
                        "cab_fondo":       st.session_state.get("spec_cab_fondo", ""),
                        "cab_altura":      st.session_state.get("spec_cab_altura", ""),
                        "sobre_recorrido": st.session_state.get("spec_sobre_recorrido", ""),
                        "pozo_dim":        st.session_state.get("spec_pozo_dim", ""),
                    })

                # autoescape: a "&" or "<" typed in a name must not corrupt the Word file
                tpl.render(context, autoescape=True)
                buf = io.BytesIO()
                tpl.save(buf)
                doc_bytes = buf.getvalue()
            except Exception as e:
                doc_bytes = None
                doc_card.error(f"❌ No se pudo generar el documento: {e}")

            if doc_bytes:
                safe_customer = re.sub(r"[^\w\-]+", "_", customer or "", flags=re.UNICODE).strip("_") or "cliente"
                out_name = f"Invoice_{safe_customer}_{pd.Timestamp('now').strftime('%Y%m%d_%H%M')}.docx"
                # Keep the file so the download button stays after the next click
                st.session_state["last_doc"] = {"name": out_name, "bytes": doc_bytes}

                # Save to DB (images for BOTH modes)
                if save_copy:
                    try:
                        invoice_id = save_invoice_blob(
                            customer=customer,
                            ubicacion=ubicacion,
                            P=P, F=F,
                            control=control,
                            door_key=door_key,
                            machine=machine,
                            hydraulic_cylinder=hydraulic_cylinder,
                            grand_venta=grand_venta_num,
                            grand_total=grand_total_num,
                            filename=out_name,
                            file_bytes=doc_bytes,
                        )
                        if st.session_state.get("custom_images"):
                            save_invoice_images(invoice_id, st.session_state.custom_images)
                        doc_card.success("✅ Guardado en el archivo.")
                    except Exception as e:
                        doc_card.error(f"❌ No se pudo guardar en el archivo: {e}")

    last_doc = st.session_state.get("last_doc")
    if last_doc:
        doc_card.download_button(
            f"Descargar Invoice ({last_doc['name']})",
            last_doc["bytes"],
            file_name=last_doc["name"],
            mime=DOCX_MIME,
            icon=":material/download:",
            key="download_last_doc",
        )


# ── Archive tab: list past invoices ─────────────────────────────────────────────
with tab_arch:
    page_title("Archivo de facturas", "Consulta, descarga o elimina las cotizaciones guardadas.")

    arch_list = card("archivo_lista")
    colA, colB = arch_list.columns([1,2])
    with colA:
        max_rows = st.number_input("Cuántas ver", min_value=5, max_value=500, value=50, step=5)
    with colB:
        search = st.text_input("Buscar por cliente (opcional)")

    try:
        rows = list_invoices(limit=max_rows)
    except Exception as e:
        rows = []
        arch_list.error(f"❌ No se pudo leer el archivo de facturas: {e}")
    if search:
        s = search.strip().lower()
        rows = [r for r in rows if s in (r["customer"] or "").lower()]

    if not rows:
        arch_list.info("No hay facturas guardadas todavía.")
    else:
        df = pd.DataFrame([
            {
                "ID": r["id"],
                "Fecha": (lambda t: "" if pd.isna(t) else t.strftime("%Y-%m-%d %H:%M"))(
                    pd.to_datetime(r["created_at"], errors="coerce")),
                "Cliente": r["customer"],
                "Ubicación": r["ubicacion"],
                "Personas": r["persons"],
                "Paradas": r["floors"],
                "Control": r["control_type"],
                "Puertas": r["door_type"],
                "Cuarto Máq.": "Sí" if r["machine_room"] else "No",
                "Hidráulico": "Sí" if r["hydraulic"] else "No",
                "SubTotal": r["grand_venta"],
                "Total": r["grand_total"],
                "Archivo": r["filename"],
            } for r in rows
        ])
        arch_list.dataframe(df, width="stretch", hide_index=True)

        arch_sel = card("archivo_factura", "Factura seleccionada")
        col_id, col_dl, col_del = arch_sel.columns([2, 1, 1], vertical_alignment="bottom")
        sel_id = col_id.number_input("ID para descargar", min_value=1, step=1, value=int(rows[0]["id"]))
        if col_dl.button("Descargar archivo guardado", icon=":material/download:", width="stretch", key="download_saved"):
            try:
                rec = fetch_invoice_file(int(sel_id))
            except Exception as e:
                rec = None
                arch_sel.error(f"❌ No se pudo leer la factura: {e}")
            if rec is None or not rec[1]:
                arch_sel.error("No se encontró el ID.")
            else:
                fname, fbytes = rec
                arch_sel.download_button(
                    "Descargar",
                    fbytes,
                    file_name=fname or f"invoice_{int(sel_id)}.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    type="primary",
                    icon=":material/download:",
                )
        if col_del.button("Eliminar factura", icon=":material/delete:", width="stretch", key="delete_invoice"):
            try:
                 delete_invoice(int(sel_id))
                 arch_sel.success(f"Factura con ID {sel_id} eliminada.")
            except Exception as e:
                arch_sel.error(f"No se pudo eliminar la factura: {e}")
        # --- Image gallery for this invoice ---
        arch_sel.markdown("#### Imágenes guardadas")
        try:
            imgs_db = get_invoice_images(int(sel_id))
        except Exception as e:
            imgs_db = []
            arch_sel.warning(f"No se pudieron leer las imágenes: {e}")
        if not imgs_db:
            arch_sel.info("Esta factura no tiene imágenes guardadas aún.")
        else:
            cols = arch_sel.columns(4)
            for i, img in enumerate(imgs_db):
                with cols[i % 4]:
                    try:
                        st.image(img["image_bytes"], width="stretch")
                    except Exception:
                        st.caption("⚠️ Imagen dañada")
                    title = (img.get("title") or "").strip()
                    desc  = (img.get("description") or "").strip()
                    if title or desc:
                        st.caption(f"**{title}** — {desc}".strip(" —"))

                    st.download_button(
                        "Descargar imagen",
                        data=img["image_bytes"],
                        file_name=f"invoice_{sel_id}_img_{img['id']}.jpg",
                        key=f"dlimg_{img['id']}"
                    )
                    if st.button("Eliminar imagen", key=f"delimg_{img['id']}"):
                        delete_invoice_image(img["id"])
                        st.success("Imagen eliminada.")
                        st.rerun()  # refresh gallery

        # --- Add more images to this invoice ---
        with arch_sel.expander("Agregar imágenes a esta factura", icon=":material/add_photo_alternate:"):
            up_more = st.file_uploader(
                "Sube 1–4 imágenes", type=["png","jpg","jpeg"], accept_multiple_files=True, key="arch_add_uploader"
            )
            add_title = st.text_input("Título (opcional)", key="arch_img_title")
            add_desc  = st.text_area("Descripción (opcional)", key="arch_img_desc")
            if st.button("Guardar imágenes", key="arch_img_save"):
                new_imgs = []
                for f in (up_more or [])[:4]:
                    try:
                        new_imgs.append({"title": add_title, "desc": add_desc, "bytes": shrink_image(f.getvalue())})
                    except ValueError as e:
                        st.warning(f"«{f.name}» se omitió: {e}")
                if new_imgs:
                    try:
                        save_invoice_images(int(sel_id), new_imgs)
                    except Exception as e:
                        st.error(f"❌ No se pudieron guardar las imágenes: {e}")
                    else:
                        st.success("Imágenes agregadas.")
                        st.rerun()
                else:
                    st.info("No subiste imágenes.")


