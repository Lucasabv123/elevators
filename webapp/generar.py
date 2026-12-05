"""Generar factura: the quote form, the live quote and the Word document."""
import json
import time
from datetime import datetime
from typing import Literal
from urllib.parse import quote as urlquote

import pandas as pd
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

import core
import doc_text
from webapp.archivo import ECUADOR, MAX_UPLOAD_BYTES

router = APIRouter()

MAX_IMAGES = 300                # a ceiling against runaway requests, not a limit people meet
MAX_LINES = 500
LIBRARY_SIZE = 24
SPEC_LABELS_HYDRAULIC = [
    ("plataforma_interna", "Tamaño de la plataforma interna (mm)"),
    ("altura_cabina", "Altura de la cabina (mm)"),
    ("tamano_ducto", "Tamaño del ducto (mm)"),
    ("puerta_cabina", "Puerta de cabina"),
]
SPEC_LABELS_TRACTION = [
    ("ducto_ancho", "Dimensiones del ducto: Ancho (mm)"),
    ("ducto_fondo", "Dimensiones del ducto: Fondo (mm)"),
    ("cab_ancho", "Dimensiones de cabina: Ancho (mm)"),
    ("cab_fondo", "Dimensiones de cabina: Fondo (mm)"),
    ("sobre_recorrido", "Sobre recorrido (mm)"),
    ("cab_altura", "Dimensiones de cabina: Altura libre (mm)"),
    ("pozo_dim", "Dimensión del pozo (mm)"),
]
CATEGORY_LABEL = {"normal": "Normales", "hydraulic": "Hidráulicas"}


# ── What the browser sends ─────────────────────────────────────────────────────
class MotorNuevo(BaseModel):
    desc: str = Field("MOTOR CUSTOM", max_length=200)
    cap: float = Field(ge=200, le=2000)
    venta: float = Field(0, ge=0, le=10_000_000)
    costo: float = Field(0, ge=0, le=10_000_000)


class Entrada(BaseModel):
    """The equipment and prices typed in the form."""
    persons: int = Field(1, ge=1, le=17)
    floors: int = Field(1, ge=1, le=50)
    control: Literal["Monarch", "Heytech"] = "Monarch"
    encoder: bool = False
    doors: Literal["manuales", "automaticas", "sin_puertas"] = "manuales"
    machine_room: bool = True
    hydraulic: bool = False
    gearless: bool = True
    envio: float = Field(0, ge=0, le=10_000_000)
    cabina: float = Field(0, ge=0, le=10_000_000)
    costo_cabina: float = Field(0, ge=0, le=10_000_000)
    motor_id: str | None = Field(None, max_length=200)
    motor_custom: MotorNuevo | None = None

    def ctx(self) -> dict:
        return core.make_ctx(
            persons=self.persons, floors=self.floors, machine_room=self.machine_room,
            door_type=self.doors, control_type=self.control, encoder=self.encoder,
            hydraulic_cylinder=self.hydraulic, gearless=self.gearless)

    def quote(self) -> dict:
        custom = None
        if self.motor_custom:
            m = self.motor_custom
            custom = {"description": m.desc.strip() or "MOTOR CUSTOM", "cap_kg": m.cap,
                      "venta": m.venta, "costo": m.costo}
        return core.build_quote(
            parts_table(), self.ctx(), cabina_price=self.cabina, shipping_cost=self.envio,
            cabina_cost=self.costo_cabina, chosen_motor_id=self.motor_id, custom_motor=custom)


class Linea(BaseModel):
    desc: str = Field("", max_length=500)
    qty: float = Field(0, ge=0, le=1_000_000)
    costo: float = Field(0, ge=0, le=100_000_000)
    venta: float = Field(0, ge=0, le=100_000_000)


class Imagen(BaseModel):
    tipo: Literal["nueva", "guardada"]
    archivo: int | None = Field(None, ge=0, lt=MAX_IMAGES)     # position among the uploaded files
    id: int | None = None                                      # id of a photo saved earlier
    titulo: str = Field("", max_length=200)
    desc: str = Field("", max_length=2000)
    categoria: str = Field("normal", max_length=40)


class Pedido(BaseModel):
    """Everything needed to write the Word document."""
    entrada: Entrada
    cliente: str = Field("", max_length=200)
    fecha: str = Field("", max_length=40)
    ubicacion: str = Field("", max_length=300)
    lineas: list[Linea] | None = Field(None, max_length=MAX_LINES)   # only when edited by hand
    specs: dict[str, str] = {}
    imagenes: list[Imagen] = Field([], max_length=MAX_IMAGES)
    conjunto: Literal["auto", "hydraulic", "normal", "both"] = "auto"
    obra_civil: bool = False
    guardar: bool = True
    textos: dict[str, str] = {}      # wording changed for this document only ({paragraph key: text})


# ── Helpers ────────────────────────────────────────────────────────────────────
PARTS_TTL = 60          # seconds the parts table is kept in memory between quotes
_parts_cache = {"at": 0.0, "df": None}


def parts_table() -> pd.DataFrame:
    """The parts table, read from the database at most once a minute."""
    now = time.monotonic()
    if _parts_cache["df"] is None or now - _parts_cache["at"] > PARTS_TTL:
        df = core.load_parts()
        try:        # a fingerprint of the content: answers worked out for it stay good while it is the same
            mark = (tuple(df.columns), int(pd.util.hash_pandas_object(df, index=False).sum()))
        except Exception:
            mark = object()
        if mark != _parts_cache.get("mark"):
            _answers.clear()
        _parts_cache.update(df=df, at=now, mark=mark)
    return _parts_cache["df"]


# Quotes already worked out for the parts table in memory ({the inputs: the answer}).
# The same inputs always give the same quote, so asking again costs nothing.
MAX_ANSWERS = 300
_answers: dict[str, dict] = {}


def forget_parts():
    """Call after the parts table changes."""
    _parts_cache["df"] = None


_all_motors = {"df": None, "motors": []}


def _every_motor() -> list[dict]:
    """Every motor in the parts table, worked out once per load of the table."""
    df = parts_table()
    if _all_motors["df"] is not df:
        _all_motors["motors"], _all_motors["df"] = _motors(core.get_all_motors(df)), df
    return _all_motors["motors"]


def _motor_view(row) -> dict:
    cap = core._cap_from_row(row)
    return {
        "id": str(row.get("part_id") or ""),
        "desc": " ".join(str(row.get("description") or "").split()),
        "cap": cap,
        "costo": core._num(row.get("costo")),
        "venta": core._num(row.get("venta")),
        "personas": core.persons_for_capacity(cap),
    }


def _motors(df) -> list[dict]:
    if df is None or df.empty:
        return []
    return [_motor_view(r) for r in df.to_dict("records")]


def _line_views(table: pd.DataFrame) -> list[dict]:
    return [{"desc": r["Description"], "qty": core._num(r["Qty"]),
             "costo": core.parse_money(r["Costo Unitario"]), "venta": core.parse_money(r["Unit Price (VTA)"])}
            for r in table.to_dict("records")]


def _lines_frame(lineas: list[Linea]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"Description": ln.desc, "Qty": ln.qty, "Costo Unitario": ln.costo, "Unit Price (VTA)": ln.venta}
         for ln in lineas],
        columns=["Description", "Qty", "Costo Unitario", "Unit Price (VTA)"])


def _categories() -> list[str]:
    cats = {"normal", "hydraulic"}
    try:
        cats.update(core.get_db_categories())
    except Exception:
        pass
    return sorted(cats, key=lambda c: (c not in CATEGORY_LABEL, c))


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _saved_quote(inv_id: int):
    """A stored quote, ready to refill the form (None if there is none)."""
    data = core.get_quote_data(inv_id)
    if not isinstance(data, dict):
        return None
    try:
        pedido = Pedido.model_validate(data)
    except ValidationError:
        return None
    alive = {im["id"] for im in core.list_invoice_images(inv_id)}
    pedido.imagenes = [im for im in pedido.imagenes if im.tipo == "guardada" and im.id in alive]
    return pedido.model_dump()


# ── Pages and actions ──────────────────────────────────────────────────────────
@router.get("/")
def generar(request: Request, desde: int | None = None):
    saved, aviso = None, ""
    if desde is not None:
        saved = _saved_quote(desde)
        if saved is None:
            aviso = "Esa factura no guardó los datos de su cotización, así que no se puede reabrir."
    try:
        forget_parts()                      # opening the page always shows current prices
        no_parts = parts_table().empty
    except Exception:
        no_parts = True
    state = {
        "guardada": saved,
        "categorias": _categories(),
        "etiquetas": CATEGORY_LABEL,
        "max_imagenes": MAX_IMAGES,
    }
    return request.app.state.render(
        request, "generar.html", title="Nueva cotización",
        hoy=datetime.now(ECUADOR).strftime("%d/%m/%Y"),
        specs_h=SPEC_LABELS_HYDRAULIC, specs_t=SPEC_LABELS_TRACTION,
        no_parts=no_parts, aviso=aviso, reabierta=saved is not None,
        # "<" is escaped so the data can sit inside a <script> tag
        state_json=json.dumps(state, ensure_ascii=False).replace("<", "\\u003c"),
    )


@router.post("/cotizacion")
def cotizacion(entrada: Entrada):
    """The quote for the inputs on screen. Called every time one of them changes."""
    parts_table()                           # reloads the parts when due, forgetting old answers
    key = entrada.model_dump_json()
    if key not in _answers:
        answer = _work_out(entrada)
        if len(_answers) >= MAX_ANSWERS:
            _answers.clear()
        _answers[key] = answer
    return _answers.get(key) or _work_out(entrada)


def _work_out(entrada: Entrada) -> dict:
    q = entrada.quote()
    ctx = q["ctx"]
    table, totals = core.finalize_quote(pd.DataFrame(q["lines"]))
    motor = None
    if q["motor"] is not None and not q["motor"].empty:
        motor = _motor_view(q["motor"].iloc[0])
        motor["manual"] = q["motor_is_manual"]
        motor["fuera_de_estandar"] = 0 < motor["cap"] < q["target_kg"]
    return {
        "hidraulico": bool(ctx["hydraulic_cylinder"]),
        "objetivo_kg": q["target_kg"],
        "rama": core._branch_name(ctx),
        "motor": motor,
        "motores": _motors(q["offered"]),
        "motores_cumplen": not q["eligible"].empty,
        "todos_los_motores": _every_motor(),
        "lineas": _line_views(table),
        "totales": totals,
        "capacidad": q["capacity"],
        "firma": core._lines_signature(q["lines"]),
    }


@router.post("/motores")
def guardar_motor(entrada: Entrada):
    """Keep a motor typed in by hand in the parts table, for future quotes."""
    if entrada.motor_custom is None:
        return _error("Faltan los datos del motor.")
    m = entrada.motor_custom
    part_id = f"MOTOR_USER_{datetime.now(ECUADOR).strftime('%Y%m%d_%H%M%S')}"
    try:
        core.add_part(core._build_new_motor_row(
            part_id, m.desc.strip() or "MOTOR CUSTOM", m.cap, m.venta, m.costo, entrada.ctx()))
    except Exception as e:
        return _error(f"No se pudo guardar el motor: {e}", 500)
    forget_parts()
    return {"id": part_id}


@router.get("/imagenes/biblioteca")
def biblioteca():
    try:
        return {"imagenes": core.list_recent_images(LIBRARY_SIZE)}
    except Exception as e:
        return _error(f"No se pudo leer la biblioteca de imágenes: {e}", 500)


@router.get("/imagenes/{image_id}/miniatura")
def miniatura(image_id: int):
    thumb = core.thumb_for(image_id)
    if thumb is None:
        return Response(status_code=404)
    return Response(thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


class _Stop(Exception):
    """The document cannot be written; carries the answer for the browser."""
    def __init__(self, response):
        self.response = response


async def _build(datos: str, fotos: list[UploadFile]) -> dict:
    """Write the Word document for a request. Used to generate it and to preview it."""
    try:
        pedido = Pedido.model_validate_json(datos)
    except ValidationError as e:
        campo = ".".join(str(p) for p in e.errors()[0]["loc"])
        raise _Stop(_error(f"Hay un dato que no es válido ({campo}). Revisa el formulario."))
    entrada = pedido.entrada

    # --- Images, in the order shown on the page ---
    uploads = [f for f in fotos if f.filename][:MAX_IMAGES]
    saved_ids = [im.id for im in pedido.imagenes if im.tipo == "guardada" and im.id is not None]
    try:
        saved_bytes = core.fetch_image_bytes(saved_ids) if saved_ids else {}
    except Exception as e:
        raise _Stop(_error(f"No se pudieron leer las imágenes guardadas: {e}", 500))
    images = []
    for im in pedido.imagenes:
        if im.tipo == "nueva":
            if im.archivo is None or im.archivo >= len(uploads):
                continue
            raw = await uploads[im.archivo].read(MAX_UPLOAD_BYTES + 1)
            if len(raw) > MAX_UPLOAD_BYTES:
                raise _Stop(_error(f"«{uploads[im.archivo].filename}» pesa más de 25 MB."))
            nombre = uploads[im.archivo].filename
        else:
            raw, nombre = saved_bytes.get(im.id), im.titulo or "una imagen guardada"
            if not raw:
                continue
        try:
            data = core.shrink_image(raw)
        except ValueError:
            raise _Stop(_error(f"«{nombre}» no se pudo leer como imagen. Quítala y vuelve a intentar."))
        images.append({"bytes": data, "title": im.titulo.strip(), "desc": im.desc.strip(),
                       "category": im.categoria.strip() or "normal"})

    q = entrada.quote()
    ctx = q["ctx"]
    is_hydraulic = bool(ctx["hydraulic_cylinder"])
    usable = core.usable_images(core.pick_images_for_export(images, pedido.conjunto, is_hydraulic))
    aviso = ""
    if images and not usable:
        aviso = "El Word se generó sin imágenes: ninguna es del conjunto elegido."

    # --- Lines: the table edited by hand if there is one, else the computed quote ---
    source = _lines_frame(pedido.lineas) if pedido.lineas is not None else pd.DataFrame(q["lines"])
    table, totals = core.finalize_quote(source)

    allowed_specs = core.SPEC_KEYS_HYDRAULIC if is_hydraulic else core.SPEC_KEYS_TRACTION
    specs = {k: str(pedido.specs.get(k, ""))[:200] for k in allowed_specs}
    # --- Wording: the standard texts, then the changes made for this document ---
    try:
        texts = core.get_standard_texts(is_hydraulic)
    except Exception:
        texts = {}
    texts.update(doc_text.clean_texts(pedido.textos))
    try:
        doc = core.render_invoice_docx(
            is_hydraulic=is_hydraulic, images=usable, date_str=pedido.fecha, customer=pedido.cliente,
            ubicacion=pedido.ubicacion, persons=entrada.persons, floors=entrada.floors,
            door_text=core.DOOR_TEXT[entrada.doors], machine_room=entrada.machine_room,
            encoder=bool(ctx["encoder"]), capacity=q["capacity"], shipping_cost=entrada.envio,
            lines=table.to_dict("records"), grand_total=totals["iva"], grand_venta=totals["venta"],
            include_civil=pedido.obra_civil, specs=specs, texts=texts)
    except Exception as e:
        raise _Stop(_error(f"No se pudo generar el documento: {e}", 500))
    return {"pedido": pedido, "doc": doc, "images": images, "totals": totals, "specs": specs,
            "aviso": aviso, "is_hydraulic": is_hydraulic}


@router.get("/textos")
def textos(hidraulico: bool = False):
    """The fixed wording of the Word template, for the editor on the page."""
    try:
        return {"plantilla": core.template_for(hidraulico)[1], "secciones": core.document_sections(hidraulico),
                "vista_previa": doc_text.preview_available()}
    except Exception as e:
        return _error(f"No se pudieron leer los textos del documento: {e}", 500)


@router.post("/vista-previa")
async def vista_previa(datos: str = Form(...), fotos: list[UploadFile] = File(default=[])):
    """Pictures of the pages the Word document would have. Saves nothing."""
    try:
        built = await _build(datos, fotos)
    except _Stop as stop:
        return stop.response
    try:
        pages = await run_in_threadpool(doc_text.docx_page_images, built["doc"])
    except doc_text.PreviewUnavailable as e:
        return _error(str(e), 503)
    return {"paginas": [doc_text.data_url(p) for p in pages], "aviso": built["aviso"]}


@router.post("/generar")
async def generar_word(datos: str = Form(...), fotos: list[UploadFile] = File(default=[])):
    try:
        built = await _build(datos, fotos)
    except _Stop as stop:
        return stop.response
    pedido, doc, images, totals = built["pedido"], built["doc"], built["images"], built["totals"]
    specs, aviso, is_hydraulic, entrada = built["specs"], built["aviso"], built["is_hydraulic"], pedido.entrada

    filename = core.invoice_filename(pedido.cliente)
    headers = {
        "Content-Disposition": "attachment; filename=\"{}\"; filename*=UTF-8''{}".format(
            filename.encode("ascii", "ignore").decode() or "invoice.docx", urlquote(filename)),
        "X-Factura-Nombre": urlquote(filename),
    }
    if pedido.guardar:
        try:
            inv_id = core.save_invoice_blob(
                customer=pedido.cliente, ubicacion=pedido.ubicacion, P=entrada.persons, F=entrada.floors,
                control=entrada.control, door_key=entrada.doors, machine=entrada.machine_room,
                hydraulic_cylinder=is_hydraulic, grand_venta=totals["venta"], grand_total=totals["iva"],
                filename=filename, file_bytes=doc)
            core.save_invoice_images(inv_id, images)
            # Keep the quote itself so it can be reopened: its photos now belong to this invoice
            stored = pedido.model_dump()
            stored["specs"] = specs
            stored["imagenes"] = [
                {"tipo": "guardada", "id": row["id"], "titulo": row["title"] or "",
                 "desc": row["description"] or "", "categoria": row["category"]}
                for row in core.list_invoice_images(inv_id)]
            core.save_quote_data(inv_id, stored)
            headers["X-Factura-Id"] = str(inv_id)
        except Exception as e:
            # The document exists: hand it over and say the copy was not kept
            aviso = (aviso + " " + f"No se pudo guardar en el archivo: {e}"[:300]).strip()
    if aviso:
        headers["X-Factura-Aviso"] = urlquote(aviso)
    return Response(doc, media_type=core.DOCX_MIME, headers=headers)
