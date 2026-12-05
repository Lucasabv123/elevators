"""Rules, database and Word export for the invoice app.

Nothing in this file depends on Streamlit (or any web framework), so the same
code can sit behind the current Streamlit screens and behind the new website.
"""
import base64
import hashlib
import io
import json
import math
import os
import re
import threading
import unicodedata
from collections import OrderedDict
from datetime import datetime, timezone
from math import ceil

import pandas as pd
import sqlalchemy as sa
from docx.shared import Mm
from docxtpl import DocxTemplate, InlineImage
from PIL import Image, ImageOps
from sqlalchemy import text

import doc_text
import etl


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
    wanted = {"category": "TEXT", "image_bytes": blob_type, "sha1": "TEXT"}   # sha1: same photo, same value
    try:
        with engine.begin() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("invoice_images")}
            for name, typ in wanted.items():
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE invoice_images ADD COLUMN {name} {typ}"))
    except Exception:
        # ignore if it already exists or DB doesn’t support ALTER in this context
        pass

def _ensure_invoices_columns():
    # quote_json: the inputs and lines of the quote, so it can be reopened later
    try:
        with engine.begin() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("invoices")}
            if "quote_json" not in cols:
                conn.execute(text("ALTER TABLE invoices ADD COLUMN quote_json TEXT"))
    except Exception:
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
        # the standard wording of the Word documents, one row per template
        conn.execute(text("CREATE TABLE IF NOT EXISTS doc_texts (template VARCHAR(20) PRIMARY KEY, texts_json TEXT)"))
    _ensure_invoice_images_columns()
    _ensure_invoices_columns()



# regex for weight fallback
WEIGHT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*kg", flags=re.IGNORECASE)

MOTOR_GROUPS = {
    "AKIS-VF3X 9KW": "double_drum_990",
    "AKIS-ZF603KW/DT": "double_drum_250",
}

def _parts_count() -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM parts_rules")).scalar() or 0)


def init_db():
    """Create missing tables; load the parts from the Excel on a brand-new database."""
    _run_schema()
    # A brand-new database has no parts yet: load them from the Excel so the
    # app is usable right away instead of showing an empty/broken page.
    try:
        if _parts_count() == 0 and os.path.exists(etl.EXCEL_FILE):
            etl.load_excel_to_db()
    except Exception:
        pass
    return True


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


INVOICE_LIST_COLS = """id, created_at, customer, ubicacion, persons, floors,
                    control_type, door_type, machine_room, hydraulic,
                    grand_venta, grand_total, filename"""


def _fold(s) -> str:
    """Lower-case without accents, so "alamos" finds "Álamos"."""
    s = unicodedata.normalize("NFKD", str(s or "").casefold())
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def as_utc(value):
    """A stored `created_at` (datetime or text, kept in UTC) as an aware datetime, or None."""
    if value in (None, ""):
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def find_invoices(limit=50, offset=0, search: str | None = None, place: str | None = None,
                  date_from=None, date_to=None, tz=timezone.utc,
                  price_min: float | None = None, price_max: float | None = None):
    """One page of invoices, newest first, and how many match in all.

    `search` keeps customers containing that text and `place` does the same
    for the location. `date_from` / `date_to` (dates, both included) are days
    as seen in the time zone `tz`. `price_min` / `price_max` bound the total
    con IVA, both included.
    """
    needle, where = _fold(search).strip(), _fold(place).strip()
    by_price = price_min is not None or price_max is not None
    limit, offset = int(limit), max(0, int(offset))
    sql = f"""
        SELECT {INVOICE_LIST_COLS},
               (quote_json IS NOT NULL) AS has_quote
        FROM invoices
        ORDER BY created_at DESC, id DESC
        """
    with engine.begin() as conn:
        if not (needle or where or date_from or date_to or by_price):
            rows = conn.execute(text(sql + " LIMIT :limit OFFSET :offset"),
                                {"limit": limit, "offset": offset}).mappings().all()
            total = int(conn.execute(text("SELECT COUNT(*) FROM invoices")).scalar() or 0)
            return list(rows), total
        # Matching is done here, not in SQL: SQLite and Postgres disagree on
        # upper/lower case for accented letters. These rows carry no files.
        rows = conn.execute(text(sql)).mappings().all()

    def keep(r) -> bool:
        if needle and needle not in _fold(r["customer"]):
            return False
        if where and where not in _fold(r["ubicacion"]):
            return False
        if by_price:
            total = float(r["grand_total"] or 0)
            if (price_min is not None and total < price_min) or (price_max is not None and total > price_max):
                return False
        if date_from or date_to:
            made = as_utc(r["created_at"])
            if made is None:
                return False
            day = made.astimezone(tz).date()
            if (date_from and day < date_from) or (date_to and day > date_to):
                return False
        return True

    found = [r for r in rows if keep(r)]
    return found[offset: offset + limit], len(found)


def invoice_price_bounds() -> tuple[float, float]:
    """Smallest and largest total con IVA among the saved invoices (0, 0 when there are none)."""
    with engine.connect() as conn:
        lo, hi = conn.execute(text("SELECT MIN(grand_total), MAX(grand_total) FROM invoices")).one()
    return float(lo or 0), float(hi or 0)


def slider_scale(lo: float, hi: float, vmin: float | None = None, vmax: float | None = None) -> dict:
    """Round ends and a step of about a hundredth of the span, for a price slider.

    `usable` is False when every price is the same, so there is nothing to slide.
    """
    lo, hi = float(lo or 0), float(hi or 0)
    span = hi - lo
    step = max(1, 10 ** math.floor(math.log10(span / 100))) if span > 0 else 1
    lo, hi = math.floor(lo / step) * step, math.ceil(hi / step) * step
    vmin = lo if vmin is None else min(max(vmin, lo), hi)
    vmax = hi if vmax is None else min(max(vmax, lo), hi)
    if vmin > vmax:
        vmin, vmax = vmax, vmin
    return {"lo": int(lo), "hi": int(hi), "step": int(step), "vmin": _trim(vmin), "vmax": _trim(vmax),
            "usable": span > 0, "active": span > 0 and (vmin > lo or vmax < hi)}


def _trim(x: float):
    return int(x) if float(x).is_integer() else round(float(x), 2)


def list_invoices(limit=50, search: str | None = None):
    """Newest first. `search` keeps only customers containing that text."""
    return find_invoices(limit=limit, search=search)[0]


def count_invoices() -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM invoices")).scalar() or 0)


def get_invoice(inv_id: int):
    """One invoice without its Word file, or None."""
    with engine.connect() as conn:
        row = conn.execute(
            text(f"""SELECT {INVOICE_LIST_COLS}, (quote_json IS NOT NULL) AS has_quote
                     FROM invoices WHERE id = :id"""),
            {"id": int(inv_id)}
        ).mappings().one_or_none()
    return dict(row) if row is not None else None


def save_quote_data(inv_id: int, data: dict):
    """Keep the quote's inputs and lines next to the Word file."""
    with engine.begin() as conn:
        conn.execute(text("UPDATE invoices SET quote_json = :q WHERE id = :id"),
                     {"q": json.dumps(data, ensure_ascii=False), "id": int(inv_id)})


def get_quote_data(inv_id: int):
    with engine.connect() as conn:
        row = conn.execute(text("SELECT quote_json FROM invoices WHERE id = :id"),
                           {"id": int(inv_id)}).one_or_none()
    if row is None or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except ValueError:
        return None


def list_invoice_images(inv_id: int) -> list[dict]:
    """Titles of an invoice's photos, without loading the photos themselves."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("""SELECT id, title, description, category FROM invoice_images
                    WHERE invoice_id = :id AND image_bytes IS NOT NULL ORDER BY id"""),
            {"id": int(inv_id)}
        ).mappings().all()
    return [{**dict(r), "category": r["category"] or "normal"} for r in rows]


def fetch_invoice_image(inv_id: int, image_id: int):
    """Bytes of one photo of that invoice, or None."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT image_bytes FROM invoice_images WHERE id = :id AND invoice_id = :inv"),
            {"id": int(image_id), "inv": int(inv_id)}
        ).one_or_none()
    return _blob(row[0]) if row is not None and row[0] is not None else None


def image_mime(data: bytes) -> str:
    return "image/png" if bytes(data[:8]) == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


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
        conn.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": int(inv_id)})
    forget_thumbs()

def save_invoice_images(inv_id: int, imgs: list[dict]):
    rows = [
        dict(
            invoice_id=int(inv_id),
            title=str(i.get("title") or "")[:200],
            description=str(i.get("desc") or "")[:2000],
            category=(str(i.get("category") or "normal").strip() or "normal")[:40],
            image_bytes=bytes(i["bytes"]),
            sha1=hashlib.sha1(bytes(i["bytes"])).hexdigest(),
        )
        for i in (imgs or [])
        if isinstance(i.get("bytes"), (bytes, bytearray, memoryview)) and len(i["bytes"]) > 0
    ]
    if not rows:
        return
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO invoice_images (invoice_id, title, description, image_bytes, category, sha1)
                VALUES (:invoice_id, :title, :description, :image_bytes, :category, :sha1)
            """),
            rows,
        )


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


def get_db_categories() -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT DISTINCT category FROM invoice_images")).all()
    return sorted({(r[0] or "normal").strip() or "normal" for r in rows})


def delete_invoice_image(image_id: int):
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM invoice_images WHERE id = :id"), {"id": int(image_id)})
    forget_thumbs()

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
    allowed["cap_kg"] = [_cap_kg(r) for r in allowed.to_dict("records")]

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

    motors["__label__"] = [_fmt(r) for r in motors.to_dict("records")]
    return allowed, motors

def get_all_motors(parts_df: pd.DataFrame) -> pd.DataFrame:
    """Every motor in DB (any branch) with cap_kg parsed, accessories excluded."""
    df = parts_df.copy()
    df["description"] = df["description"].fillna("").astype(str)
    df["cap_kg"] = [_cap_kg(r) for r in df.to_dict("records")]
    is_motor = df["description"].str.contains(r"\bmotor\b", case=False, na=False) & (df["cap_kg"] > 0)
    exclude  = df["description"].str.contains(BAD_WORDS_RE, na=False)
    return df.loc[is_motor & ~exclude].copy()

def persons_for_capacity(cap_kg: float) -> int:
    try:
        return max(1, int(math.floor(float(cap_kg) / 75.0)))
    except Exception:
        return 1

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

    for part in rules.to_dict("records"):     # plain dicts: much quicker than iterrows()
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



def logo_png(path, height: int = 120) -> bytes:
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


def finalize_quote(working_df: pd.DataFrame):
    """Clean an (edited) quote table and recompute its totals.

    Returns (table formatted for display / Word, totals) where totals has the
    keys "venta" (sin IVA), "iva" (con IVA) and "costo".
    """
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

    totals = {
        "venta": float(working_df["Line Total (VTA)"].round(2).sum()),
        "iva":   float(working_df["Line Total (IVA)"].round(2).sum()),
        "costo": float(working_df["Total Costo"].round(2).sum()),
    }

    # Format as currency for display / export
    for col in QUOTE_MONEY_COLS:
        working_df[col] = working_df[col].apply(fmt_money)
    return working_df[QUOTE_COLS], totals


# ── Motor choice ───────────────────────────────────────────────────────────────
def motor_ctx_key(ctx: dict, tgt: int) -> str:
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


def tags_for_motor_row(r: pd.Series) -> dict:
    pid  = str(r.get("part_id", ""))
    desc = (r.get("description") or "").lower()
    group = MOTOR_GROUPS.get(pid, "")
    is_double = ("doble" in desc and "tambor" in desc) or group.startswith("double_drum")
    return {
        "chosen_motor_pid": pid,
        "chosen_motor_cap": _cap_from_row(r),
        "motor_group": group,              # e.g., "double_drum_990"
        "is_double_drum": bool(is_double),
    }


def is_chosen_motor_valid(chosen_df, allowed_df: pd.DataFrame, tgt: int) -> bool:
    if chosen_df is None or chosen_df.empty:
        return False
    r = chosen_df.iloc[0]
    pid = str(r.get("part_id", ""))
    cap = _cap_from_row(r)
    # must still exist in this branch and meet capacity
    allowed_ids = set(allowed_df["part_id"].astype(str))
    return (pid in allowed_ids) and (cap >= float(tgt))


def eligible_motors(motors: pd.DataFrame, P: int) -> pd.DataFrame:
    """Motors of this branch that carry at least 75 kg per person, smallest first."""
    min_required = 75 * int(P or 0)  # raw demand (kg)
    cap_num = pd.to_numeric(motors["cap_kg"], errors="coerce").fillna(0.0)
    return motors.loc[cap_num >= min_required] \
                 .sort_values(["cap_kg", "costo", "venta"], na_position="last")


BLANK_MOTOR_TAGS = {
    "chosen_motor_pid": "",
    "chosen_motor_cap": 0.0,
    "motor_group": "",
    "is_double_drum": False,
}


def parts_for_quote(parts_df_full: pd.DataFrame, ctx: dict, active_motor_df):
    """Parts that apply to this elevator, with exactly one motor row (or none).

    Returns (parts_df, ctx2): ctx2 is ctx plus the tags of the motor in use, so
    parts that depend on the motor (bundles) are picked correctly.
    """
    ctx2 = {**ctx}
    if active_motor_df is not None and not active_motor_df.empty:
        ctx2.update(tags_for_motor_row(active_motor_df.iloc[0]))

    # IMPORTANT: re-run branch split with the augmented ctx so bundle parts can key off motor
    allowed2, _ = _branch_split(parts_df_full, ctx2)

    # Keep exactly one motor line: the selected/auto motor
    is_motor_allowed2 = allowed2["description"].str.contains(r"\bmotor\b", case=False, na=False)
    if active_motor_df is not None and not active_motor_df.empty:
        parts_df = pd.concat([allowed2[~is_motor_allowed2], active_motor_df], ignore_index=True)
    else:
        parts_df = allowed2.copy()
    return parts_df, ctx2


# ── Word document ──────────────────────────────────────────────────────────────
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
SPEC_KEYS_HYDRAULIC = ("plataforma_interna", "altura_cabina", "tamano_ducto", "puerta_cabina")
SPEC_KEYS_TRACTION = (
    "ducto_ancho", "ducto_fondo", "cab_ancho", "cab_fondo",
    "cab_altura", "sobre_recorrido", "pozo_dim",
)


def pick_images_for_export(imgs_all, choice: str, hydraulic: bool) -> list:
    """Which of the invoice's images go in the Word file (any number, none included)."""
    imgs_all = imgs_all or []
    imgs_h = [i for i in imgs_all if (i.get("category") or "normal") == "hydraulic"]
    imgs_n = [i for i in imgs_all if (i.get("category") or "normal") == "normal"]
    if choice == "hydraulic":
        return imgs_h
    if choice == "normal":
        return imgs_n
    if choice == "both":
        return imgs_h + imgs_n                 # hydraulic first, then normal
    # auto
    base = imgs_h if hydraulic else imgs_n
    if base:
        return base
    # fallback if the preferred set is empty
    return imgs_n if hydraulic else imgs_h


def usable_images(images) -> list:
    return [ci for ci in (images or [])
            if isinstance(ci.get("bytes"), (bytes, bytearray)) and len(ci["bytes"]) > 0]


# A photo in the Word file fills this box (the page's text area is 159 mm wide).
DOC_IMAGE_MAX_W_MM = 150
DOC_IMAGE_MAX_H_MM = 110


def doc_image_size_mm(data: bytes) -> tuple[float, float]:
    """Width and height for a photo in the Word file: as big as the box allows, never stretched."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = ImageOps.exif_transpose(im).size
    except Exception:
        return float(DOC_IMAGE_MAX_W_MM), 0.0
    if w <= 0 or h <= 0:
        return float(DOC_IMAGE_MAX_W_MM), 0.0
    scale = min(DOC_IMAGE_MAX_W_MM / w, DOC_IMAGE_MAX_H_MM / h)
    return round(w * scale, 1), round(h * scale, 1)


def invoice_filename(customer: str) -> str:
    safe_customer = re.sub(r"[^\w\-]+", "_", customer or "", flags=re.UNICODE).strip("_") or "cliente"
    return f"Invoice_{safe_customer}_{pd.Timestamp('now').strftime('%Y%m%d_%H%M')}.docx"


def template_for(is_hydraulic: bool) -> tuple[str, str]:
    """The Word template for the equipment and the short name its texts are stored under."""
    return (TEMPLATE_HYDRAULIC, "h") if is_hydraulic else (TEMPLATE_TRACTION, "t")


def get_standard_texts(is_hydraulic: bool) -> dict:
    """The wording saved for every new document of this template ({paragraph key: text})."""
    with engine.connect() as conn:
        row = conn.execute(text("SELECT texts_json FROM doc_texts WHERE template = :t"),
                           {"t": template_for(is_hydraulic)[1]}).one_or_none()
    if row is None or not row[0]:
        return {}
    try:
        return doc_text.clean_texts(json.loads(row[0]))
    except ValueError:
        return {}


def save_standard_texts(is_hydraulic: bool, texts: dict):
    key = template_for(is_hydraulic)[1]
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM doc_texts WHERE template = :t"), {"t": key})
        conn.execute(text("INSERT INTO doc_texts (template, texts_json) VALUES (:t, :j)"),
                     {"t": key, "j": json.dumps(doc_text.clean_texts(texts), ensure_ascii=False)})


def document_sections(is_hydraulic: bool) -> list[dict]:
    """The template's wording for the editor: each paragraph with its original and its standard text."""
    path, prefix = template_for(is_hydraulic)
    try:
        standard = get_standard_texts(is_hydraulic)
    except Exception:
        standard = {}
    return [{"titulo": sec["titulo"],
             "parrafos": [dict(p, original=p["texto"], texto=standard.get(p["id"], p["texto"]))
                          for p in sec["parrafos"]]}
            for sec in doc_text.template_sections(path, prefix)]


def render_invoice_docx(
    *, is_hydraulic: bool, images: list, date_str: str, customer: str, ubicacion: str,
    persons: int, floors: int, door_text: str, machine_room: bool, encoder: bool,
    capacity, shipping_cost: float, lines: list, grand_total: float, grand_venta: float,
    include_civil: bool, specs: dict | None = None, texts: dict | None = None,
) -> bytes:
    """Fill the Word template and return the .docx bytes.

    texts: wording changes for the template's fixed text ({paragraph key: new text}).
    """
    specs = specs or {}
    path, prefix = template_for(is_hydraulic)
    tpl = DocxTemplate(doc_text.apply_texts(path, prefix, texts or {}))

    images_info = []
    for ci in images:
        width_mm, _ = doc_image_size_mm(ci["bytes"])
        inline = InlineImage(tpl, io.BytesIO(ci["bytes"]), width=Mm(width_mm))
        caption = str(ci.get("title") or "").strip()
        if ci.get("desc"):
            caption = (caption + " — " + str(ci["desc"]).strip()).strip(" —")
        images_info.append({"image": inline, "text": caption})

    # --- Build context (specs always included; obra civil separate) ---
    context = {
        "date": date_str,
        "customer_name": customer,
        "floors": floors,
        "persons": persons,
        "door_text": door_text,
        "machine_room_text": "Con cuarto de máquinas" if machine_room else "Sin cuarto de máquinas",
        "encoder_text": "Con encoder" if encoder else "No encoder",
        "capacity": f"{capacity:.0f} kg" if capacity else "n/a",
        "ubicacion": ubicacion,
        "shipping_cost": f"${shipping_cost:,.2f}",
        "lines": lines,
        "grand_total": f"${grand_total:,.2f}",
        "grand_venta": f"${grand_venta:,.2f}",
        "images": images_info,
        "include_civil": include_civil,    # obra civil stays independent
        "is_hydraulic": is_hydraulic,      # handy for template conditionals
    }
    for key in (SPEC_KEYS_HYDRAULIC if is_hydraulic else SPEC_KEYS_TRACTION):
        context[key] = specs.get(key, "")

    # autoescape: a "&" or "<" typed in a name must not corrupt the Word file
    tpl.render(context, autoescape=True)
    buf = io.BytesIO()
    tpl.save(buf)
    return buf.getvalue()


# ── Whole quote in one call ────────────────────────────────────────────────────
DOOR_TEXT = {
    "manuales": "Puertas manuales",
    "automaticas": "Puertas automáticas",
    "sin_puertas": "Sin puertas",
}


def make_ctx(*, persons: int, floors: int, machine_room: bool, door_type: str,
             control_type: str, encoder: bool, hydraulic_cylinder: bool, gearless: bool) -> dict:
    """The names the formulas in the parts table can use.

    The hydraulic cylinder only exists for up to 3 persons and 3 stops, and the
    encoder choice only for Heytech controls.
    """
    persons, floors = int(persons), int(floors)
    return {
        "P": persons, "F": floors,
        "machine_room": bool(machine_room),
        "door_type": door_type,
        "control_type": control_type,
        "encoder": bool(encoder) and control_type == "Heytech",
        "hydraulic_cylinder": bool(hydraulic_cylinder) and persons <= 3 and floors <= 3,
        "gearless": bool(gearless),
    }


def build_quote(parts_df_full: pd.DataFrame, ctx: dict, *, cabina_price: float = 0.0,
                shipping_cost: float = 0.0, cabina_cost: float = 0.0,
                chosen_motor_id: str | None = None, custom_motor: dict | None = None) -> dict:
    """Everything the quote screen needs for one set of inputs.

    The motor is, in this order: custom_motor (a motor typed in by hand, with
    the keys part_id, description, cap_kg, venta, costo), the motor
    chosen_motor_id if it is one of the motors offered for these inputs, or
    the smallest motor that carries the load. No motor with a hydraulic cylinder.
    """
    allowed, motors = _branch_split(parts_df_full, ctx)
    tgt = target_capacity_kg(ctx["P"])
    eligible = motors.iloc[0:0]
    offered = motors.iloc[0:0]
    active, manual = None, False
    if not ctx.get("hydraulic_cylinder"):
        eligible = eligible_motors(motors, ctx["P"])
        offered = eligible if not eligible.empty else motors
        if custom_motor:
            row = _build_new_motor_row(
                custom_motor.get("part_id") or "MOTOR_CUSTOM", custom_motor.get("description") or "MOTOR CUSTOM",
                _num(custom_motor.get("cap_kg")), _num(custom_motor.get("venta")), _num(custom_motor.get("costo")), ctx)
            row["cap_kg"] = row["unit_weight"]
            active, manual = pd.DataFrame([row]), True
        elif chosen_motor_id and (offered["part_id"].astype(str) == str(chosen_motor_id)).any():
            active = offered.loc[offered["part_id"].astype(str) == str(chosen_motor_id)].iloc[[0]]
            manual = True
        elif not eligible.empty:
            active = eligible.iloc[[0]]
        parts_df, ctx2 = parts_for_quote(parts_df_full, ctx, active)
    else:
        # Cylinder selected => no motor is injected
        parts_df, ctx2 = allowed.copy(), {**ctx, **BLANK_MOTOR_TAGS}

    lines, total_iva, total_venta, capacity = compute_lines(
        ctx2, parts_df, cabina_price, shipping_cost, cabina_cost)
    return {
        "lines": lines,
        "total_iva": total_iva,
        "total_venta": total_venta,
        "capacity": capacity,
        "target_kg": tgt,
        "motor": active,          # one-row DataFrame, or None
        "motor_is_manual": manual,
        "motors": motors,         # motors of this branch
        "eligible": eligible,     # ...that carry the load
        "offered": offered,       # what a hand pick can choose from
        "ctx": ctx2,
    }


# ── Photo library ──────────────────────────────────────────────────────────────
GALLERY_INVOICE_ID = 0          # photos added in the gallery belong to no invoice


_hashes_filled = False


def _fill_image_hashes():
    """Give older photos their sha1 (one at a time, so memory stays low).

    Only the first call does anything: photos saved since then already carry theirs.
    """
    global _hashes_filled
    if _hashes_filled:
        return
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            "SELECT id FROM invoice_images WHERE sha1 IS NULL AND image_bytes IS NOT NULL")).all()]
    for image_id in ids:
        with engine.begin() as conn:
            row = conn.execute(text("SELECT image_bytes FROM invoice_images WHERE id = :id"),
                               {"id": image_id}).one_or_none()
            if row is not None and row[0] is not None:
                conn.execute(text("UPDATE invoice_images SET sha1 = :s WHERE id = :id"),
                             {"s": hashlib.sha1(bytes(_blob(row[0]))).hexdigest(), "id": image_id})
    _hashes_filled = True


def gallery_images(limit: int = 48, offset: int = 0, category: str | None = None) -> tuple[list[dict], int]:
    """Every saved photo once (the same photo kept by several invoices counts once), newest first.

    Returns one page and how many there are in all. The photos themselves are not loaded.
    """
    _fill_image_hashes()
    where, params = "image_bytes IS NOT NULL", {"limit": int(limit), "offset": max(0, int(offset))}
    if category:
        where += " AND COALESCE(NULLIF(category, ''), 'normal') = :cat"
        params["cat"] = category
    with engine.connect() as conn:
        total = int(conn.execute(text(
            f"SELECT COUNT(DISTINCT sha1) FROM invoice_images WHERE {where}"), params).scalar() or 0)
        rows = conn.execute(text(f"""
            SELECT i.id, i.title, i.description, i.category FROM invoice_images i
            JOIN (SELECT MAX(id) AS id FROM invoice_images WHERE {where} GROUP BY sha1) latest ON latest.id = i.id
            ORDER BY i.id DESC LIMIT :limit OFFSET :offset"""), params).mappings().all()
    return [{"id": int(r["id"]), "title": r["title"] or "", "description": r["description"] or "",
             "category": r["category"] or "normal"} for r in rows], total


def list_recent_images(limit: int = 24) -> list[dict]:
    """Latest saved photos (any invoice, each photo once), without loading the photos themselves."""
    return gallery_images(limit=limit)[0]


def save_gallery_images(imgs: list[dict]):
    save_invoice_images(GALLERY_INVOICE_ID, imgs)


def delete_photo_everywhere(image_id: int) -> int:
    """Remove a photo and every stored copy of it. Word files already made keep theirs."""
    forget_thumbs()
    with engine.begin() as conn:
        row = conn.execute(text("SELECT sha1 FROM invoice_images WHERE id = :id"), {"id": int(image_id)}).one_or_none()
        if row is None:
            return 0
        if row[0]:
            return conn.execute(text("DELETE FROM invoice_images WHERE sha1 = :s"), {"s": row[0]}).rowcount
        return conn.execute(text("DELETE FROM invoice_images WHERE id = :id"), {"id": int(image_id)}).rowcount


def thumb_jpeg(data: bytes, side: int = 320) -> bytes:
    """Small JPEG preview of a photo. Raises ValueError if it cannot be read."""
    try:
        with Image.open(io.BytesIO(bytes(data))) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((side, side))
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=75)
        return out.getvalue()
    except Exception as e:
        raise ValueError(f"No se pudo leer la imagen: {e}") from e


# Small pictures of the photos, kept in memory: making one means reading the whole
# photo from the database and shrinking it. About 15 KB each.
MAX_THUMBS = 600
_thumbs: OrderedDict[int, bytes] = OrderedDict()
_thumbs_lock = threading.Lock()


def thumb_for(image_id: int):
    """The small picture of a saved photo, or None if there is no such photo."""
    with _thumbs_lock:
        if image_id in _thumbs:
            _thumbs.move_to_end(image_id)
            return _thumbs[image_id]
    data = fetch_image_bytes([image_id]).get(image_id)
    if not data:
        return None
    try:
        thumb = thumb_jpeg(data)
    except ValueError:
        return None
    with _thumbs_lock:
        _thumbs[image_id] = thumb
        while len(_thumbs) > MAX_THUMBS:
            _thumbs.popitem(last=False)
    return thumb


def forget_thumbs():
    """Called when photos are deleted, so a deleted photo is not shown from memory."""
    with _thumbs_lock:
        _thumbs.clear()


def add_part(row: dict):
    """Append one part (for example a motor typed in by hand) to the parts table."""
    save_parts(pd.concat([load_parts(), pd.DataFrame([row])], ignore_index=True))
