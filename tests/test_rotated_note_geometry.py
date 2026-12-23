"""Regression for a rotated note's overlay and write-back geometry."""
import pymupdf as fitz
import pytest

from aems_pdf_annotator import PDFAnnotator
from pathlib import Path


@pytest.mark.parametrize(
    ("rotation", "drawn"),
    [
        (90, [200, 284, 216, 300]),
        (180, [184, 284, 200, 300]),
        (270, [184, 300, 200, 316]),
    ],
)
def test_note_overlay_and_writeback(tmp_path: Path, rotation: int, drawn: list[int]) -> None:
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        note = page.add_text_annot((200, 300), "Synthetic review", icon="Comment")
        document.xref_set_key(note.xref, "Rect", "[200 476 216 492]")
        document.xref_set_key(note.xref, "F", "24")
        page.set_rotation(rotation)
        document.new_page()
        pdf = tmp_path / "synthetic.pdf"
        document.save(pdf)

    with PDFAnnotator(pdf) as annotator:
        assert annotator.get_annotations_on_page(1) == []
        (entry,) = annotator.get_annotations_on_page(0)
        assert entry.get("display_rect") == drawn
        xref = entry["xref"]
        original = ("array", "[200 476 216 492]")
        assert annotator.update_annotation_by_xref(xref, new_rect=tuple(entry["rect"]))
        assert annotator.doc.xref_get_key(xref, "Rect") == original

        assert annotator.update_annotation_by_xref(xref, new_rect=(220, 330, 236, 346))
        assert annotator.doc.xref_get_key(xref, "Rect") == ("array", "[220 446 236 462]")
        assert annotator.update_annotation_by_xref(xref, new_rect=tuple(entry["rect"]))
        assert annotator.doc.xref_get_key(xref, "Rect") == original
