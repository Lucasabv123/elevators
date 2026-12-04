"""Admin: prices of the parts and reloading them from the Excel file."""
import hashlib
import hmac
from urllib.parse import quote

import pandas as pd
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

import core
import doc_text
import etl
from webapp.generar import forget_parts

router = APIRouter(prefix="/admin")


def _is_admin(request: Request) -> bool:
    state = request.app.state
    if not state.admin_password:
        return True                       # no separate admin password: the site login is enough
    return hmac.compare_digest(str(request.session.get("admin", "")), state.admin_fingerprint)


def _table_signature(parts: pd.DataFrame) -> str:
    """Changes when rows are added, removed or reordered (prices excluded)."""
    ids = "\n".join(f"{a}|{b}" for a, b in zip(parts["part_id"].astype(str), parts["description"].astype(str)))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def _done(text: str) -> RedirectResponse:
    return RedirectResponse("/admin?ok=" + quote(text), 303)


def _page(request: Request, status: int = 200, **ctx):
    try:
        parts = core.load_parts()
    except Exception as e:
        parts, ctx["error"] = pd.DataFrame(columns=["part_id", "description", "costo", "venta"]), \
            f"No se pudieron leer las partes: {e}"
    rows = [{"n": i, "part_id": str(r["part_id"]), "description": " ".join(str(r["description"] or "").split()),
             "costo": core._num(r["costo"]), "venta": core._num(r["venta"])}
            for i, r in enumerate(parts.to_dict("records"))]
    return request.app.state.render(
        request, "admin.html", status, title="Administración", rows=rows,
        precio=core.slider_scale(min((r["venta"] for r in rows), default=0),
                                 max((r["venta"] for r in rows), default=0)),
        firma=_table_signature(parts) if len(parts) else "", **ctx)


@router.get("")
def admin(request: Request, ok: str = ""):
    if not _is_admin(request):
        return request.app.state.render(request, "admin_login.html", title="Administración", error="")
    return _page(request, ok=ok)


@router.post("/entrar")
def entrar(request: Request, password: str = Form("")):
    state = request.app.state
    render = lambda status, error: state.render(  # noqa: E731
        request, "admin_login.html", status, title="Administración", error=error)
    wait = state.guard.wait(request)
    if wait:
        return render(429, f"Demasiados intentos. Espera {wait} segundos y vuelve a probar.")
    if state.admin_password and hmac.compare_digest(password.encode(), state.admin_password.encode()):
        state.guard.passed(request)
        request.session["admin"] = state.admin_fingerprint
        return RedirectResponse("/admin", 303)
    state.guard.failed(request)
    return render(401, "Password incorrecto.")


@router.post("/precios")
async def precios(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin", 303)
    form = await request.form()
    parts = core.load_parts()
    if form.get("firma") != _table_signature(parts):
        return _page(request, 409, error="La lista de partes cambió mientras editabas. "
                                         "Se muestran los datos actuales; vuelve a hacer tus cambios.")

    def column(name: str) -> pd.Series:
        values = [str(form.get(f"{name}_{i}", "")).replace(",", "").replace("$", "").strip()
                  for i in range(len(parts))]
        numbers = pd.to_numeric(pd.Series(values, index=parts.index), errors="coerce")
        return numbers.where(numbers >= 0)                  # blank, text or negative: keep the old price

    full = parts.copy()
    new_costo, new_venta = column("costo"), column("venta")
    old_costo = pd.to_numeric(full["costo"], errors="coerce")
    old_venta = pd.to_numeric(full["venta"], errors="coerce")
    costo = new_costo.where(new_costo.notna(), old_costo)
    venta = new_venta.where(new_venta.notna(), old_venta)
    changed_venta = (venta != old_venta) & venta.notna()
    changed = int((changed_venta | ((costo != old_costo) & costo.notna())).sum())
    if not changed:
        return _done("No había cambios que guardar.")
    full["costo"], full["venta"] = costo.to_numpy(), venta.to_numpy()
    # keep the IVA price in step with the edited sale price (venta × 1.15)
    if "iva" in full.columns:
        full.loc[changed_venta, "iva"] = full.loc[changed_venta, "venta"] * 1.15
    try:
        core.save_parts(full)
    except Exception as e:
        return _page(request, 500, error=f"No se pudieron guardar los precios: {e}")
    forget_parts()
    done = "1 parte actualizada." if changed == 1 else f"{changed} partes actualizadas."
    return _done(done)


@router.post("/excel")
def excel(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin", 303)
    try:
        etl.load_excel_to_db()
    except Exception as e:
        return _page(request, 500, error=f"Error cargando datos: {e}")
    forget_parts()
    return _done("Carga completada. Las partes se actualizaron desde el Excel.")


class TextosEstandar(BaseModel):
    hidraulico: bool = False
    textos: dict[str, str] = Field({}, max_length=doc_text.MAX_TEXTS)


@router.post("/textos")
def textos_estandar(request: Request, datos: TextosEstandar):
    """Keep the wording on screen as the standard for every new document of that template."""
    if not _is_admin(request):
        return JSONResponse({"error": "Para guardar el texto estándar entra primero en Admin con su contraseña."},
                            status_code=403)
    originals = {p["id"]: p["original"] for sec in core.document_sections(datos.hidraulico) for p in sec["parrafos"]
                 if not p["fijo"]}
    keep = {k: v for k, v in doc_text.clean_texts(datos.textos).items()
            if k in originals and v.strip() != originals[k]}
    try:
        core.save_standard_texts(datos.hidraulico, keep)
    except Exception as e:
        return JSONResponse({"error": f"No se pudo guardar: {e}"}, status_code=500)
    return {"guardados": len(keep)}
