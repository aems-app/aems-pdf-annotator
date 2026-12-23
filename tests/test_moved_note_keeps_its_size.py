"""Moving a note in the viewer must not resize its icon.

The viewer sends the marker's box on screen (20 px and more), and PyMuPDF 2 stores the
rectangle as given, so the first drag enlarged a 16 pt icon to 20 pt.
"""

from pathlib import Path

import fitz
import pytest

from aems_pdf_annotator import PDFAnnotator


def _note(path: Path, rotation: int) -> int:
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        annot = page.add_text_annot((100, 100), "Note")
        annot.update()
        xref = annot.xref
        page.set_rotation(rotation)
        doc.save(path)
    return xref


def _visual(path: Path, xref: int) -> fitz.Rect:
    """The stored /Rect as seen on the page; PyMuPDF 1 misreports annot.rect on turned pages."""
    with fitz.open(path) as doc:
        x0, y0, x1, y1 = map(float, doc.xref_get_key(xref, "Rect")[1].strip("[]").split())
        return fitz.Rect(x0, 792 - y1, x1, 792 - y0) * doc[0].rotation_matrix


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_a_moved_note_keeps_its_size_and_its_visual_top_left(tmp_path: Path, rotation: int) -> None:
    path = tmp_path / "note.pdf"
    xref = _note(path, rotation)
    before = _visual(path, xref)
    sent = fitz.Rect(300, 200, 320, 220)
    with fitz.open(path) as doc:
        wanted = sent * doc[0].rotation_matrix

    with PDFAnnotator(path) as annotator:
        for _drag in range(3):
            assert annotator.update_annotation_by_xref(xref, new_rect=tuple(sent))
        annotator.save(path)

    after = _visual(path, xref)
    assert (after.width, after.height) == pytest.approx((before.width, before.height), abs=0.1)
    assert (after.x0, after.y0) == pytest.approx((wanted.x0, wanted.y0), abs=0.1)
