"""The preview copy of the Word document is laid out the way Word lays out the real one."""
import io
import re
import shutil
import subprocess
import zipfile

import pytest

import core
import doc_text


def _document(hydraulic: bool) -> bytes:
    return core.render_invoice_docx(
        is_hydraulic=hydraulic, images=[], date_str="04/12/2026", customer="Ana", ubicacion="Quito",
        persons=3 if hydraulic else 6, floors=3 if hydraulic else 5, door_text="Puertas automáticas",
        machine_room=True, encoder=False, capacity=450, shipping_cost=0, lines=[], grand_total=23000,
        grand_venta=20000, include_civil=True, specs={})


def _margins(docx: bytes) -> tuple[int, int]:
    xml = zipfile.ZipFile(io.BytesIO(docx)).read("word/document.xml").decode()
    m = re.search(r'<w:pgMar [^>]*w:top="(\d+)"[^>]*w:bottom="(\d+)"', xml)
    return int(m.group(1)), int(m.group(2))


@pytest.mark.parametrize("hydraulic", [False, True])
def test_preview_copy_keeps_text_clear_of_the_letterhead(hydraulic):
    original = _document(hydraulic)
    assert _margins(original) == (1440, 1440)
    copy = doc_text.layout_like_word(original)
    top, bottom = _margins(copy)
    assert 4300 < top < 4500 and 4300 < bottom < 4500      # under the header art, over the footer art
    parts = zipfile.ZipFile(io.BytesIO(copy))
    assert b"wrapTopAndBottom" not in parts.read("word/header1.xml")
    assert parts.read("word/media/image1.png") == zipfile.ZipFile(io.BytesIO(original)).read("word/media/image1.png")


def test_a_file_that_is_not_a_document_is_left_alone():
    assert doc_text.layout_like_word(b"nada") == b"nada"


@pytest.mark.parametrize("hydraulic, pages", [
    (False, {"propone": 2, "CARACTERISTICAS": 3, "CIVIL": 4, "PAGO": 4}),
    (True, {"propone": 2, "CARACTERISTICAS": 3, "aterrizaje": 4, "Dispositivo": 5, "CIVIL": 6, "PAGO": 6}),
])
def test_each_table_lands_on_its_own_page_in_the_preview(tmp_path, hydraulic, pages):
    office = shutil.which("soffice") or shutil.which("libreoffice")
    if not office or not shutil.which("pdftotext"):
        pytest.skip("LibreOffice or pdftotext is not installed here")
    src = tmp_path / "doc.docx"
    src.write_bytes(doc_text.layout_like_word(_document(hydraulic)))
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
