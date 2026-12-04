"""The fixed wording of the Word templates: listing it, changing it, and a picture preview.

The templates keep their text in Word text boxes. Each box is stored twice in
the file (a modern copy and a fallback copy for old Word versions), so every
change is written to both.

Nothing here touches the database or the web framework.
"""
import base64
import functools
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zlib

from docx import Document
from docx.oxml.ns import qn

_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

MAX_TEXT_LEN = 3000
MAX_TEXTS = 600

# Names shown to people instead of the template's own placeholders
FRIENDLY = {
    "customer_name": "cliente",
    "date": "fecha",
    "ubicacion": "ubicación",
    "floors": "paradas",
    "persons": "personas",
    "capacity": "capacidad",
    "door_text": "puertas",
    "machine_room_text": "cuarto de máquinas",
    "encoder_text": "encoder",
    "shipping_cost": "envío",
    "grand_venta": "total sin IVA",
    "grand_total": "total con IVA",
    "ducto_ancho": "ducto ancho",
    "ducto_fondo": "ducto fondo",
    "cab_ancho": "cabina ancho",
    "cab_fondo": "cabina fondo",
    "cab_altura": "cabina altura",
    "sobre_recorrido": "sobre recorrido",
    "pozo_dim": "dimensión del pozo",
    "plataforma_interna": "plataforma interna",
    "altura_cabina": "altura de la cabina",
    "tamano_ducto": "tamaño del ducto",
    "puerta_cabina": "puerta de cabina",
}
_FROM_FRIENDLY = {v.lower(): k for k, v in FRIENDLY.items()}

_PLACEHOLDER_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_CONTROL_RE = re.compile(r"\{%.*?%\}")
_BRACKET_RE = re.compile(r"\[([^\[\]]{1,40})\]")
_PRIVATE_USE_RE = re.compile("[-]")           # bullets drawn with a symbol font

SECTION_TITLES = [                                        # first match wins
    ("Referencia:", "Carta de presentación"),
    ("propone la siguiente", "Propuesta"),
    ("SUBTOTAL SIN IVA", "Tabla de precio"),
    ("CARACTERISTICAS DEL ASCENSOR", "Características del ascensor"),
    ("Puerta de aterrizaje", "Materiales, control e instalación"),
    ("Dispositivo de Seguridad", "Dispositivos de seguridad"),
    ("OBRA CIVIL", "Trabajos de obra civil"),
    ("FORMA DE PAGO", "Forma de pago y tiempo de entrega"),
]


# ── Reading the template ───────────────────────────────────────────────────────
def _raw_text(p) -> str:
    return "".join(t.text or "" for t in p.iter(qn("w:t")))


def to_friendly(raw: str) -> str:
    """Template text as people see it: «[paradas]» instead of «{{ floors }}»."""
    text = _PRIVATE_USE_RE.sub("", raw)
    text = _PLACEHOLDER_RE.sub(lambda m: "[" + FRIENDLY.get(m.group(1), m.group(1)) + "]", text)
    return text.strip()


def from_friendly(text: str) -> str:
    """What people typed, as template text. Anything that could be read as template code is defused."""
    text = " ".join(str(text).replace("\r", "\n").split("\n"))[:MAX_TEXT_LEN]
    text = _PRIVATE_USE_RE.sub("", text)
    for a, b in (("{{", "{ {"), ("}}", "} }"), ("{%", "{ %"), ("%}", "% }"), ("{#", "{ #"), ("#}", "# }")):
        while a in text:
            text = text.replace(a, b)

    def swap(m):
        name = _FROM_FRIENDLY.get(" ".join(m.group(1).lower().split()))
        return "{{ " + name + " }}" if name else m.group(0)
    return _BRACKET_RE.sub(swap, text)


def _boxes(body):
    """Pairs of (modern copy, fallback copy) for every text box, in document order."""
    return list(zip(body.iter(_MC + "Choice"), body.iter(_MC + "Fallback")))


def _key(prefix: str, box: int, index: int, raw: str) -> str:
    return f"{prefix}{box}-{index}-{zlib.crc32(raw.encode('utf-8')):08x}"


def _walk(path: str, prefix: str):
    """Yield (box number, key, paragraph, its twin in the fallback copy) for the editable paragraphs."""
    doc = Document(path)
    for b, (choice, fallback) in enumerate(_boxes(doc.element.body)):
        ps, twins = list(choice.iter(qn("w:p"))), list(fallback.iter(qn("w:p")))
        if [_raw_text(p) for p in ps] != [_raw_text(p) for p in twins]:
            continue                                     # copies out of step: leave this box alone
        for i, (p, twin) in enumerate(zip(ps, twins)):
            raw = _raw_text(p)
            if not raw.strip() or _CONTROL_RE.search(raw):
                continue
            yield doc, b, _key(prefix, b, i, raw), p, twin


@functools.lru_cache(maxsize=4)
def _sections_cached(path: str, prefix: str, mtime: float):
    sections, by_box = [], {}
    for _doc, b, key, p, _twin in _walk(path, prefix):
        raw = _raw_text(p)
        sec = by_box.get(b)
        if sec is None:
            sec = by_box[b] = {"titulo": "", "parrafos": [], "_rows": {}, "_all": ""}
            sections.append(sec)
        sec["_all"] += raw + "\n"
        row = next((a for a in p.iterancestors() if a.tag == qn("w:tr")), None)
        fila = None
        if row is not None:
            fila = sec["_rows"].setdefault(id(row), len(sec["_rows"]))
        text = to_friendly(raw)
        sec["parrafos"].append({
            "id": key, "texto": text, "fila": fila,
            # a cell that is only a value from the form cannot be reworded
            "fijo": bool(_PLACEHOLDER_RE.fullmatch(raw.strip())),
        })
    for sec in sections:
        blob = sec.pop("_all")
        sec.pop("_rows")
        sec["titulo"] = next((title for needle, title in SECTION_TITLES if needle in blob),
                             sec["parrafos"][0]["texto"][:60])
    return sections


def template_sections(path: str, prefix: str) -> list[dict]:
    """The wording of a template, box by box. Do not change the returned objects."""
    return _sections_cached(path, prefix, os.path.getmtime(path))


def clean_texts(texts, limit: int = MAX_TEXTS) -> dict:
    """Only well-formed {key: text} pairs."""
    out = {}
    if isinstance(texts, dict):
        for k, v in list(texts.items())[:limit]:
            if isinstance(k, str) and isinstance(v, str) and len(k) <= 40:
                out[k] = v[:MAX_TEXT_LEN]
    return out


# ── Changing the template ──────────────────────────────────────────────────────
def _set_text(p, text: str):
    """Replace the paragraph's words, keeping the look of its longest stretch of text."""
    runs = []
    for r in p.iter(qn("w:r")):
        ts = [t for t in r.iter(qn("w:t"))]
        own = "".join(t.text or "" for t in ts)
        if ts and not (own and not _PRIVATE_USE_RE.sub("", own).strip() and _PRIVATE_USE_RE.search(own)):
            runs.append((len(own.strip()), ts))          # bullet-only runs stay as they are
    if not runs:
        return
    carrier = max(runs, key=lambda item: item[0])[1]
    for _n, ts in runs:
        for t in ts:
            t.text = ""
    carrier[0].text = text
    carrier[0].set(_XML_SPACE, "preserve")


def apply_texts(path: str, prefix: str, texts: dict):
    """The template with the given wording changes: a path if nothing changes, else a file-like object."""
    texts = clean_texts(texts)
    if not texts:
        return path
    doc, changed = None, False
    for doc, _b, key, p, twin in _walk(path, prefix):
        if key not in texts:
            continue
        new = from_friendly(texts[key])
        if new.strip() == _PRIVATE_USE_RE.sub("", _raw_text(p)).strip():
            continue
        _set_text(p, new)
        _set_text(twin, new)
        changed = True
    if not changed:
        return path
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


# ── Preview: the Word file as pictures of its pages ────────────────────────────
class PreviewUnavailable(RuntimeError):
    pass


_preview_lock = threading.Lock()
_PROFILE = os.path.join(tempfile.gettempdir(), "lca_office_profile")


def preview_available() -> bool:
    return bool(_office() and shutil.which("pdftoppm"))


def _office():
    return shutil.which("soffice") or shutil.which("libreoffice")


_EMU_PER_PT = 12700
_HEADER_LINE_PT = 13.4            # one line of the header's own paragraph, which Word keeps under the art
_ANCHOR_RE = re.compile(r"<wp:anchor\b.*?</wp:anchor>", re.S)
_WRAP_PUSH = "<wp:wrapTopAndBottom/>"


def _art_edges(xml: str, page_height_pt: float):
    """Lowest bottom edge and highest top edge (in points) of page-anchored art that pushes text away."""
    bottoms, tops = [], []
    for m in _ANCHOR_RE.finditer(xml):
        shape = m.group(0)
        pos = re.search(r'<wp:positionV relativeFrom="page">\s*<wp:posOffset>(-?\d+)</wp:posOffset>', shape)
        size = re.search(r'<wp:extent [^>]*cy="(\d+)"', shape)
        if _WRAP_PUSH not in shape or not pos or not size:
            continue
        top = int(pos.group(1)) / _EMU_PER_PT
        bottom = top + int(size.group(1)) / _EMU_PER_PT
        if bottom < page_height_pt / 2:
            bottoms.append(bottom)
        elif top > page_height_pt / 2:
            tops.append(top)
    return (max(bottoms) if bottoms else None), (min(tops) if tops else None)


def layout_like_word(docx: bytes) -> bytes:
    """A copy of the document that LibreOffice lays out the way Word does. Only for the preview.

    The templates' letterhead is a picture in the header and another in the footer, set to push
    text above and below them. Word starts every page's text under the header picture and ends it
    over the footer picture. LibreOffice makes the text dodge the pictures instead, which moves the
    text boxes of some pages onto the wrong page. Here the same room is given as plain page margins.
    """
    import zipfile
    try:
        zin = zipfile.ZipFile(io.BytesIO(docx))
        document = zin.read("word/document.xml").decode("utf-8")
        size = re.search(r'<w:pgSz [^>]*w:h="(\d+)"', document)
        if not size:
            return docx
        page_h = int(size.group(1)) / 20
        parts, top, bottom = {}, None, None
        for name in zin.namelist():
            if not re.fullmatch(r"word/(header|footer)\d*\.xml", name):
                continue
            xml = zin.read(name).decode("utf-8")
            low, high = _art_edges(xml, page_h)
            if "header" in name and low is not None:
                top = max(top or 0, low + _HEADER_LINE_PT)
            elif "footer" in name and high is not None:
                bottom = max(bottom or 0, page_h - high)
            else:
                continue
            parts[name] = xml.replace(_WRAP_PUSH, "<wp:wrapNone/>")
        if not parts:
            return docx

        def margin(side: str, points):
            def swap(m):
                return m.group(1) + str(max(int(m.group(2)), round(points * 20))) + m.group(3)
            return re.sub(r'(<w:pgMar [^>]*w:%s=")(\d+)(")' % side, swap, document)
        if top:
            document = margin("top", top)
        if bottom:
            document = margin("bottom", bottom)
        parts["word/document.xml"] = document

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
            for item in zin.infolist():
                out.writestr(item, parts.get(item.filename, zin.read(item.filename)))
        return buf.getvalue()
    except Exception:
        return docx                                       # better an imperfect preview than none


def docx_page_images(docx: bytes, *, dpi: int = 80, max_pages: int = 15, timeout: int = 90) -> list[bytes]:
    """JPEG pictures of the first pages of a Word file, drawn by LibreOffice."""
    office, pdftoppm = _office(), shutil.which("pdftoppm")
    if not office or not pdftoppm:
        raise PreviewUnavailable("La vista previa no está instalada en este servidor.")
    if not _preview_lock.acquire(timeout=timeout):
        raise PreviewUnavailable("La vista previa está ocupada. Vuelve a intentar en un momento.")
    try:
        with tempfile.TemporaryDirectory(prefix="lca_prev_") as tmp:
            src = os.path.join(tmp, "doc.docx")
            with open(src, "wb") as f:
                f.write(layout_like_word(docx))
            env = dict(os.environ, HOME=tmp)
            try:
                subprocess.run(
                    [office, f"-env:UserInstallation=file://{_PROFILE}", "--headless", "--norestore",
                     "--convert-to", "pdf", "--outdir", tmp, src],
                    check=True, capture_output=True, timeout=timeout, env=env)
                subprocess.run(
                    [pdftoppm, "-r", str(dpi), "-jpeg", "-jpegopt", "quality=80", "-l", str(max_pages),
                     os.path.join(tmp, "doc.pdf"), os.path.join(tmp, "pg")],
                    check=True, capture_output=True, timeout=timeout)
            except (subprocess.SubprocessError, OSError) as e:
                raise PreviewUnavailable("No se pudo preparar la vista previa.") from e
            pages = []
            for name in sorted(n for n in os.listdir(tmp) if n.startswith("pg") and n.endswith(".jpg")):
                with open(os.path.join(tmp, name), "rb") as f:
                    pages.append(f.read())
            if not pages:
                raise PreviewUnavailable("No se pudo preparar la vista previa.")
            return pages
    finally:
        _preview_lock.release()


def data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
