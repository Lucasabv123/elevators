"""The Word templates: every text box has a fixed place, so Word and the preview agree."""
import io
import re
import shutil
import subprocess
import zipfile

import pytest

import core


def _photo() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), (90, 140, 200)).save(buf, "JPEG")
    return buf.getvalue()


def _document(hydraulic: bool, photos: int = 0) -> bytes:
    return core.render_invoice_docx(
        is_hydraulic=hydraulic, images=[{"bytes": _photo(), "title": "Cabina", "desc": ""}] * photos, date_str="04/12/2026", customer="Ana", ubicacion="Quito",
        persons=3 if hydraulic else 6, floors=3 if hydraulic else 5, door_text="Puertas automáticas",
        machine_room=True, encoder=False, capacity=450, shipping_cost=0, lines=[], grand_total=23000,
        grand_venta=20000, include_civil=True, specs={})


def _document_xml(docx: bytes) -> str:
    return zipfile.ZipFile(io.BytesIO(docx)).read("word/document.xml").decode()


@pytest.mark.parametrize("hydraulic, boxes", [(False, 6), (True, 8)])
def test_every_text_box_is_pinned_to_its_page(hydraulic, boxes):
    """Nothing depends on how tall a program draws empty lines: boxes sit at fixed places on fixed pages."""
    xml = _document_xml(_document(hydraulic))
    assert xml.count('<wp:positionV relativeFrom="page">') == boxes
    assert 'relativeFrom="paragraph"' not in xml
    margins = re.search(r'<w:pgMar [^>]*w:top="(\d+)"[^>]*w:bottom="(\d+)"', xml)
    assert (margins.group(1), margins.group(2)) == ("4402", "4420")     # clear of the letterhead art
    for part in ("word/header1.xml", "word/footer1.xml"):
        assert b"wrapTopAndBottom" not in zipfile.ZipFile(io.BytesIO(_document(hydraulic))).read(part)


@pytest.mark.parametrize("hydraulic", [False, True])
def test_no_photos_means_no_page_for_them(hydraulic):
    xml = _document_xml(_document(hydraulic))
    assert 'w:type="page"' not in xml and "{%" not in xml
    with_photo = _document_xml(_document(hydraulic, photos=1))
    assert with_photo.count('w:type="page"') == 1 and with_photo.count("<pic:pic") == 1


@pytest.mark.parametrize("hydraulic, pages", [
    (False, {"propone": 2, "CARACTERISTICAS": 3, "CIVIL": 4, "PAGO": 4}),
    (True, {"propone": 2, "CARACTERISTICAS": 3, "aterrizaje": 4, "Dispositivo": 5, "CIVIL": 6, "PAGO": 6}),
])
def test_each_table_lands_on_its_page_when_drawn(tmp_path, hydraulic, pages):
    office = shutil.which("soffice") or shutil.which("libreoffice")
    if not office or not shutil.which("pdftotext"):
        pytest.skip("LibreOffice or pdftotext is not installed here")
    src = tmp_path / "doc.docx"
    src.write_bytes(_document(hydraulic))
    subprocess.run([office, f"-env:UserInstallation=file://{tmp_path / 'perfil'}", "--headless",
                    "--convert-to", "pdf", "--outdir", str(tmp_path), str(src)],
                   check=True, capture_output=True, timeout=120)
    text = subprocess.run(["pdftotext", "-layout", str(tmp_path / "doc.pdf"), "-"],
                          check=True, capture_output=True, text=True).stdout
    found = {}
    for number, page in enumerate(text.split("\f"), start=1):
        for word in pages:
            if word in page:
                found.setdefault(word, number)
    assert found == pages
    assert text.count("\f") == max(pages.values())                 # and no empty page after them
