"""Archivo: the saved invoices, their Word files and their photos."""
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

import core

router = APIRouter(prefix="/archivo")

ECUADOR = timezone(timedelta(hours=-5))        # no daylight saving in Ecuador
PAGE_SIZE = 25
MAX_UPLOAD_FILES = 300                         # a ceiling against runaway requests
MAX_UPLOAD_BYTES = 25 * 1024 * 1024            # per photo, before it is shrunk
DOOR_LABEL = {"manuales": "puertas manuales", "automaticas": "puertas automáticas",
              "sin_puertas": "sin puertas"}


def _when(value) -> str:
    """The database keeps UTC; show Ecuador time."""
    made = core.as_utc(value)
    if made is None:
        return str(value or "")
    return made.astimezone(ECUADOR).strftime("%d/%m/%Y %H:%M")


def _view(row) -> dict:
    """An invoice row ready for the page."""
    r = dict(row)
    bits = [f"{r['persons']} personas", f"{r['floors']} paradas", r["control_type"] or "",
            DOOR_LABEL.get(r["door_type"], r["door_type"] or "")]
    bits.append("hidráulico" if r["hydraulic"] else
                ("con cuarto de máquinas" if r["machine_room"] else "sin cuarto de máquinas"))
    r["equipo"] = " · ".join(b for b in bits if b)
    r["fecha"] = _when(r["created_at"])
    r["subtotal"] = core.fmt_money(r["grand_venta"])
    r["total"] = core.fmt_money(r["grand_total"])
    r["customer"] = r["customer"] or "(sin nombre)"
    return r


def _download(data: bytes, filename: str, media_type: str) -> Response:
    ascii_name = filename.encode("ascii", "ignore").decode().replace('"', "") or "archivo"
    return Response(data, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"})


def _back(inv_id: int, **flash) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in flash.items())
    return RedirectResponse(f"/archivo/{inv_id}" + (f"?{query}" if query else ""), 303)


def _day(value: str):
    """A date typed in the filter (2026-12-04, or 04/12/2026), or None."""
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def _page_numbers(page: int, pages: int) -> list:
    """1 … 4 5 6 … 12: first, last and the ones around the current page (None = a gap)."""
    wanted = sorted({1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)})
    out, last = [], 0
    for p in wanted:
        if p - last == 2:
            out.append(last + 1)               # a gap of one page is just that page
        elif p - last > 2:
            out.append(None)
        out.append(p)
        last = p
    return out


def _price(value: str):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 and number < 1e12 else None


@router.get("")
def lista(request: Request, q: str = "", lugar: str = "", desde: str = "", hasta: str = "",
          precio_min: str = Query("", alias="min"), precio_max: str = Query("", alias="max"),
          pagina: int = 1, eliminada: str = ""):
    q, lugar = q.strip(), lugar.strip()
    d1, d2 = _day(desde), _day(hasta)
    if d1 and d2 and d1 > d2:                  # typed the wrong way round
        d1, d2 = d2, d1
    filtros = {"q": q, "lugar": lugar, "desde": d1.isoformat() if d1 else "",
               "hasta": d2.isoformat() if d2 else ""}
    try:
        precio = core.slider_scale(*core.invoice_price_bounds(), _price(precio_min), _price(precio_max))
    except Exception:
        precio = core.slider_scale(0, 0)
    p1 = precio["vmin"] if precio["usable"] and precio["vmin"] > precio["lo"] else None   # handle at the end = no bound
    p2 = precio["vmax"] if precio["usable"] and precio["vmax"] < precio["hi"] else None
    filtros.update({"min": "" if p1 is None else p1, "max": "" if p2 is None else p2})
    filtros = {k: v for k, v in filtros.items() if v != ""}
    find = lambda page: core.find_invoices(                                   # noqa: E731
        limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE, search=q, place=lugar,
        date_from=d1, date_to=d2, tz=ECUADOR, price_min=p1, price_max=p2)
    pagina, error = max(1, min(int(pagina), 100_000)), ""
    try:
        rows, found = find(pagina)
        pages = max(1, -(-found // PAGE_SIZE))
        if pagina > pages:                     # past the end, e.g. after deleting: show the last page
            pagina = pages
            rows, found = find(pagina)
    except Exception as e:
        rows, found, pages, pagina, error = [], 0, 1, 1, f"No se pudo leer el archivo de facturas: {e}"

    def url(page: int) -> str:
        query = urlencode({**filtros, **({"pagina": page} if page > 1 else {})})
        return "/archivo" + (f"?{query}" if query else "")

    first = (pagina - 1) * PAGE_SIZE + 1
    return request.app.state.render(
        request, "archivo.html", title="Archivo de facturas",
        rows=[_view(r) for r in rows], q=q, lugar=lugar,
        desde=filtros.get("desde", ""), hasta=filtros.get("hasta", ""),
        precio=precio, filtrando=bool(filtros), found=found, first=first, last=first + len(rows) - 1,
        pagina=pagina, pages=pages, error=error,
        numbers=[{"n": p, "url": url(p) if p else ""} for p in _page_numbers(pagina, pages)],
        prev_url=url(pagina - 1) if pagina > 1 else "",
        next_url=url(pagina + 1) if pagina < pages else "",
        eliminada=eliminada,
    )


@router.get("/{inv_id}")
def detalle(request: Request, inv_id: int, ok: str = "", error: str = ""):
    inv = core.get_invoice(inv_id)
    if inv is None:
        return request.app.state.render(request, "no_encontrada.html", 404, title="Factura no encontrada")
    return request.app.state.render(
        request, "factura.html", title=f"Factura de {inv['customer'] or 'cliente'}",
        inv=_view(inv), images=core.list_invoice_images(inv_id), ok=ok, error=error,
    )


@router.get("/{inv_id}/word")
def word(inv_id: int):
    rec = core.fetch_invoice_file(inv_id)
    if rec is None or not rec[1]:
        return Response("No se encontró el archivo de esa factura.", status_code=404)
    fname, data = rec
    return _download(data, fname or f"invoice_{inv_id}.docx", core.DOCX_MIME)


@router.post("/{inv_id}/eliminar")
def eliminar(inv_id: int):
    inv = core.get_invoice(inv_id)
    if inv is None:
        return RedirectResponse("/archivo", 303)
    core.delete_invoice(inv_id)
    return RedirectResponse(f"/archivo?eliminada={quote(inv['customer'] or 'sin nombre')}", 303)


@router.get("/{inv_id}/imagenes/{image_id}")
def imagen(inv_id: int, image_id: int, descargar: int = 0):
    data = core.fetch_invoice_image(inv_id, image_id)
    if not data:
        return Response(status_code=404)
    mime = core.image_mime(data)
    if descargar:
        ext = "png" if mime == "image/png" else "jpg"
        return _download(data, f"invoice_{inv_id}_img_{image_id}.{ext}", mime)
    return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@router.post("/{inv_id}/imagenes/{image_id}/eliminar")
def eliminar_imagen(inv_id: int, image_id: int):
    if core.fetch_invoice_image(inv_id, image_id) is None:
        return _back(inv_id, error="Esa imagen ya no existe.")
    core.delete_invoice_image(image_id)
    return _back(inv_id, ok="Imagen eliminada.")


@router.post("/{inv_id}/imagenes")
async def agregar_imagenes(inv_id: int, fotos: list[UploadFile] = File(default=[]),
                           titulo: str = Form(""), descripcion: str = Form("")):
    if core.get_invoice(inv_id) is None:
        return RedirectResponse("/archivo", 303)
    fotos = [f for f in fotos if f.filename]
    if not fotos:
        return _back(inv_id, error="No subiste imágenes.")
    new, skipped = [], []
    for f in fotos[:MAX_UPLOAD_FILES]:
        data = await f.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            skipped.append(f"«{f.filename}» pesa más de 25 MB")
            continue
        try:
            new.append({"title": titulo.strip(), "desc": descripcion.strip(), "bytes": core.shrink_image(data)})
        except ValueError:
            skipped.append(f"«{f.filename}» no se pudo leer como imagen")
    if len(fotos) > MAX_UPLOAD_FILES:
        skipped.append(f"se aceptan hasta {MAX_UPLOAD_FILES} imágenes a la vez")
    if new:
        try:
            core.save_invoice_images(inv_id, new)
        except Exception as e:
            return _back(inv_id, error=f"No se pudieron guardar las imágenes: {e}")
    flash = {}
    if new:
        flash["ok"] = "1 imagen agregada." if len(new) == 1 else f"{len(new)} imágenes agregadas."
    if skipped:
        flash["error"] = "Se omitió: " + "; ".join(skipped) + "."
    return _back(inv_id, **flash)
