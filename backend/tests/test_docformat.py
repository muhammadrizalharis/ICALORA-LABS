"""Penggantian teks di tempat: tata letak, objek, dan simbol di sekitarnya tidak boleh berubah."""

import io

import docx
import pymupdf

from app.services.docformat.common import paraphrase_ok
from app.services.docformat.docx_edit import collect_units, open_docx, save_docx
from app.services.docformat.pdf_edit import PdfEditor

_BODY = (
    "Penelitian ini membahas pengaruh media pembelajaran digital terhadap hasil belajar "
    "mahasiswa pada mata kuliah pemrograman dasar selama satu semester penuh di kampus. "
)
_NEW = (
    "Studi ini mengkaji dampak media pembelajaran digital atas capaian belajar mahasiswa "
    "dalam mata kuliah pemrograman dasar sepanjang satu semester penuh di kampus."
)


def _pdf(draw=None) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "1. Pendahuluan", fontname="tibo", fontsize=14)
    words, y, line = _BODY.split(), 120, ""
    for w in words:
        if pymupdf.get_text_length(line + w, "tiro", 11) > 430:
            page.insert_text((72, y), line.strip(), fontname="tiro", fontsize=11)
            y, line = y + 14, ""
        line += w + " "
    page.insert_text((72, y), line.strip(), fontname="tiro", fontsize=11)
    if draw:
        draw(page)
    return doc.tobytes()


def test_pdf_paragraph_is_replaced_and_heading_stays():
    ed = PdfEditor(_pdf())
    paras = ed.editable()
    assert len(paras) == 1
    paras[0].new_text = _NEW
    ed.apply()
    out = pymupdf.open(stream=ed.save())[0]
    text = " ".join(out.get_text().split())
    assert _NEW in text
    assert "Penelitian ini membahas" not in text
    assert "1. Pendahuluan" in text


def test_pdf_paragraph_with_mark_over_a_word_is_left_alone():
    ed = PdfEditor(_pdf(lambda pg: pg.draw_line((150, 111), (157, 111))))
    assert ed.editable() == []


def test_pdf_neighbour_glyph_hit_by_erasing_restores_the_paragraph(monkeypatch):
    from app.services.docformat import pdf_edit

    ed = PdfEditor(_pdf())
    ed.editable()[0].new_text = _NEW
    monkeypatch.setattr(pdf_edit, "_damaged", lambda *a: True)
    ed.drop_harmful()
    assert all(p.new_text is None for p in ed.paras)


def test_docx_formatting_and_objects_survive():
    d = docx.Document()
    d.add_heading("Pendahuluan", 1)
    p = d.add_paragraph("Penelitian ini memakai metode ")
    p.add_run("machine learning").italic = True
    p.add_run(" untuk memprediksi hasil belajar 120 mahasiswa pada semester ganjil tahun ini [3].")
    d.add_table(1, 2).cell(0, 0).text = "Nilai"
    buf = io.BytesIO()
    d.save(buf)
    doc = open_docx(buf.getvalue())
    units = collect_units(doc)
    assert len(units) == 1
    new = (
        "Dengan \u27e61:machine learning\u27e7, studi ini memperkirakan capaian belajar 120 "
        "mahasiswa sepanjang semester ganjil tahun ini [3]."
    )
    assert paraphrase_ok(units[0].text, new)
    units[0].apply(new)
    out = docx.Document(io.BytesIO(save_docx(doc)))
    para = out.paragraphs[1]
    assert para.text.startswith("Dengan machine learning, studi ini")
    assert [r.text for r in para.runs if r.italic] == ["machine learning"]
    assert out.paragraphs[0].style.name == "Heading 1"
    assert out.tables[0].cell(0, 0).text == "Nilai"


def test_paraphrase_that_changes_facts_or_language_is_rejected():
    src = "Rata-rata nilai mahasiswa pada kelas ini adalah 84,5 dan berbeda nyata dari kelas lain."
    assert not paraphrase_ok(src, src.replace("84,5", "85,4").replace("adalah", "yaitu"))
    assert not paraphrase_ok(
        src, "The average score of the students in this class is 84,5 and it differs from others."
    )


def test_pdf_list_item_and_next_paragraph_are_not_merged():
    """Butir berakhir baris pendek, lalu paragraf baru menjorok sedikit: dua paragraf terpisah."""
    doc = pymupdf.open()
    page = doc.new_page()
    full = "metode ini dipakai untuk menguji setiap kelompok data secara berulang dan"
    end = 90 + pymupdf.get_text_length(full, "tiro", 12)
    lines = [
        (90, "1) Tahap pertama membersihkan data penelitian dari nilai hilang, lalu"),
        (90, full), (90, full), (90, full), (90, "hasil yang stabil."),
        (99, "Sesudah pengelompokan, ciri dominan pada tiap kelompok ditelaah oleh"),
        (72, "peneliti dan dibandingkan dengan temuan pada penelitian terdahulu juga."),
    ]
    for k, (x, t) in enumerate(lines):
        page.insert_text((x, 100 + 16 * k), t, fontname="tiro", fontsize=12)
    assert end < 560
    ed = PdfEditor(doc.tobytes())
    assert not any("stabil" in p.text and "Sesudah" in p.text for p in ed.paras)


def test_pdf_sentence_fragment_is_not_rewritten():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 120), "kecil daripada toleransi yang sudah ditentukan peneliti pada",
                     fontname="tiro", fontsize=11)
    page.insert_text((72, 134), "tahap awal, sehingga tiga kelompok diberi nama sesuai cirinya.",
                     fontname="tiro", fontsize=11)
    assert PdfEditor(doc.tobytes()).editable() == []
