"""A note icon has one size on a page, however often the file is saved.

Defect of 2026-12-23: with PyMuPDF 2.x every save of a wide page (a phone photo, A3) enlarged every
icon again, 26 -> 33 -> 55 -> 90 pt on A3, because the size was derived from the icon's present one.
PyMuPDF 1.x always reported 16 pt there and hid it.
"""

from pathlib import Path

import fitz
import pytest

from aems_pdf_annotator.core import (
    NOTE_ICON_REFERENCE_WIDTH,
    NOTE_ICON_SIZE,
    PDFAnnotator,
    _scale_note_icons,
)


def _page_with_note(width: float, stored_size: float) -> fitz.Document:
    """A saved file whose single note has ``stored_size`` in the file, whatever PyMuPDF draws."""
    doc = fitz.open()
    page = doc.new_page(width=width, height=1700)
    note = page.add_text_annot((60, 100), "5/6 p.", icon="Star")
    top = page.rect.height - 100
    doc.xref_set_key(note.xref, "Rect", f"[60 {top - stored_size} {60 + stored_size} {top}]")
    data = doc.tobytes()
    note = page = None
    doc.close()
    return fitz.open("pdf", data)


def _stored(doc: fitz.Document) -> tuple[float, float, float]:
    """Left edge, top edge and width of the note as the file holds them."""
    page = doc[0]
    note = next(page.annots())
    x0, y0, x1, y1 = map(float, doc.xref_get_key(note.xref, "Rect")[1].strip("[]").split())
    assert x1 - x0 == pytest.approx(y1 - y0, abs=0.01)
    return x0, page.rect.height - y1, x1 - x0


@pytest.mark.parametrize("width", [842.0, 1191.0, 2566.0])
@pytest.mark.parametrize("already", [16.0, 20.0, 26.5, 90.5, 300.0])
def test_the_size_follows_the_page_and_not_the_present_size(width: float, already: float) -> None:
    doc = _page_with_note(width, already)
    wanted = NOTE_ICON_SIZE * width / NOTE_ICON_REFERENCE_WIDTH

    for _save in range(3):
        _scale_note_icons(doc)
        assert _stored(doc) == pytest.approx((60, 100, wanted), abs=0.01)


def test_a_standard_page_is_left_alone() -> None:
    doc = _page_with_note(612.0, 20.0)
    _scale_note_icons(doc)
    assert _stored(doc) == pytest.approx((60, 100, 20), abs=0.01)


def test_saving_a_file_again_and_again_keeps_the_icons(tmp_path: Path) -> None:
    path = tmp_path / "graded.pdf"
    doc = _page_with_note(1191.0, 16.0)
    doc.save(path)
    doc.close()

    sizes = []
    for _save in range(4):
        with PDFAnnotator(path) as annotator:
            annotator.save(path)
        with fitz.open(path) as saved:
            sizes.append(_stored(saved)[2])

    assert sizes == pytest.approx([NOTE_ICON_SIZE * 1191.0 / NOTE_ICON_REFERENCE_WIDTH] * 4, abs=0.01)
