"""Galería: every saved photo, to tick for the next Word document, add to or delete."""
from urllib.parse import quote, urlencode

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

import core
from webapp.archivo import MAX_UPLOAD_BYTES, MAX_UPLOAD_FILES, _download, _page_numbers
from webapp.generar import CATEGORY_LABEL, _categories

router = APIRouter()

PAGE_SIZE = 48


def _back(**flash) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in flash.items())
    return RedirectResponse("/galeria" + (f"?{query}" if query else ""), 303)


@router.get("/galeria")
def galeria(request: Request, tipo: str = "", pagina: int = 1, ok: str = "", error: str = ""):
    tipo = tipo.strip()[:40]
    pagina = max(1, min(int(pagina), 100_000))
    try:
        fotos, found = core.gallery_images(PAGE_SIZE, (pagina - 1) * PAGE_SIZE, tipo or None)
        pages = max(1, -(-found // PAGE_SIZE))
        if pagina > pages:
            pagina = pages
            fotos, found = core.gallery_images(PAGE_SIZE, (pagina - 1) * PAGE_SIZE, tipo or None)
        categorias = _categories()
    except Exception as e:
        fotos, found, pages, pagina, categorias = [], 0, 1, 1, ["normal", "hydraulic"]
        error = f"No se pudieron leer las imágenes: {e}"

    def url(page: int) -> str:
        query = urlencode({**({"tipo": tipo} if tipo else {}), **({"pagina": page} if page > 1 else {})})
        return "/galeria" + (f"?{query}" if query else "")

    first = (pagina - 1) * PAGE_SIZE + 1
    return request.app.state.render(
        request, "galeria.html", title="Galería de imágenes",
        fotos=[{**f, "tipo": CATEGORY_LABEL.get(f["category"], f["category"])} for f in fotos],
        found=found, first=first, last=first + len(fotos) - 1, tipo=tipo,
        categorias=[(c, CATEGORY_LABEL.get(c, c)) for c in categorias],
        pagina=pagina, pages=pages,
        numbers=[{"n": p, "url": url(p) if p else ""} for p in _page_numbers(pagina, pages)],
        prev_url=url(pagina - 1) if pagina > 1 else "", next_url=url(pagina + 1) if pagina < pages else "",
        ok=ok, error=error,
    )


@router.get("/galeria/{image_id}")
def foto(image_id: int, descargar: int = 0):
    data = core.fetch_image_bytes([image_id]).get(image_id)
    if not data:
        return Response(status_code=404)
    mime = core.image_mime(data)
    if descargar:
        return _download(data, f"imagen_{image_id}.{'png' if mime == 'image/png' else 'jpg'}", mime)
    return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@router.post("/galeria")
async def agregar(fotos: list[UploadFile] = File(default=[]), titulo: str = Form(""),
                  tipo: str = Form("normal"), tipo_nuevo: str = Form("")):
    fotos = [f for f in fotos if f.filename]
    if not fotos:
        return _back(error="No subiste imágenes.")
    category = (tipo_nuevo.strip() or tipo.strip() or "normal")[:40]
    new, skipped = [], []
    for f in fotos[:MAX_UPLOAD_FILES]:
        data = await f.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            skipped.append(f"«{f.filename}» pesa más de 25 MB")
            continue
        try:
            name = f.filename.rsplit(".", 1)[0]
            new.append({"title": titulo.strip() or name, "desc": "", "category": category,
                        "bytes": core.shrink_image(data)})
        except ValueError:
            skipped.append(f"«{f.filename}» no se pudo leer como imagen")
    if new:
        try:
            core.save_gallery_images(new)
        except Exception as e:
            return _back(error=f"No se pudieron guardar las imágenes: {e}")
    flash = {}
    if new:
        flash["ok"] = "1 imagen agregada." if len(new) == 1 else f"{len(new)} imágenes agregadas."
    if skipped:
        flash["error"] = "Se omitió: " + "; ".join(skipped) + "."
    return _back(**flash)


@router.post("/galeria/{image_id}/eliminar")
def eliminar(image_id: int):
    if not core.delete_photo_everywhere(image_id):
        return _back(error="Esa imagen ya no existe.")
    return _back(ok="Imagen eliminada.")
