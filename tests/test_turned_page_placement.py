"""A place chosen on the page as the reader sees it is stored in unrotated PDF axes."""

from pathlib import Path

import pytest

from aems_pdf_annotator import PDFAnnotator
from aems_pdf_annotator._fitz import fitz
from aems_pdf_annotator.annotation_geometry import annotation_rect, to_pdf_space
from aems_pdf_annotator.contract import feedback_items_to_annotations


@pytest.mark.parametrize("size", [(600, 800), (800, 600)])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_items_are_drawn_where_the_reader_expects_them(
    tmp_path: Path, size: tuple, rotation: int
) -> None:
    source, target = tmp_path / "in.pdf", tmp_path / "out.pdf"
    with fitz.open() as doc:
        doc.new_page(width=size[0], height=size[1]).set_rotation(rotation)
        doc.save(source)
    with fitz.open(source) as doc:
        page = doc[0]
        width, height, matrix = page.rect.width, page.rect.height, page.derotation_matrix
    star = {"page": 1, "comment": "star", "is_verdict": True, "verdict": "PASS"}
    items = [
        {**star, "x_normalized": 0.87, "y_normalized": 0.76},
        {**star, "comment": "edge", "x_normalized": 1.0, "y_normalized": 1.0},
        {
            "page": 1,
            "comment": "phrase",
            "verdict": "FAIL",
            "highlight_quads": [
                [0.1, 0.2, 0.6, 0.22],
                [0.1, 0.23, 0.3, 0.25],
            ],
        },
    ]
    annotations = feedback_items_to_annotations(items, [(width, height)], grader_name="AI")
    before = [a.bbox.to_rect() for a in annotations]
    for annotation in annotations:
        to_pdf_space(annotation, width, height, rotation, matrix)
    if rotation == 0:
        assert [a.bbox.to_rect() for a in annotations] == before
    with PDFAnnotator(source) as annotator:
        assert annotator.add_annotations(annotations) == 3
        annotator.save(target)
    with fitz.open(target) as doc:
        page = doc[0]
        found = {note.info["content"]: note for note in page.annots()}
        for name in ("star", "edge") if rotation else ("star",):
            note = next(value for key, value in found.items() if name in key)
            for drawn in (True, False):
                assert page.rect.contains(
                    annotation_rect(page, note, drawn=drawn) * page.rotation_matrix
                )
            if name == "star":
                shown = annotation_rect(page, note) * page.rotation_matrix
                assert abs(shown.x0 - 0.87 * width) < 13
                assert abs(shown.y0 - 0.76 * height) < 13
        phrase = next(value for key, value in found.items() if "phrase" in key)
        points = [fitz.Point(v) * page.rotation_matrix for v in phrase.vertices]
        xs, ys = [p.x for p in points], [p.y for p in points]
        assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx(
            (0.1 * width, 0.2 * height, 0.6 * width, 0.25 * height), abs=0.05
        )


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_a_highlight_is_one_band_along_the_line_as_shown(
    tmp_path: Path, rotation: int, edit: bool
) -> None:
    """MuPDF rounds the ends of a quad, so its corners must follow the reading direction."""
    source, target = tmp_path / "in.pdf", tmp_path / "out.pdf"
    with fitz.open() as doc:
        doc.new_page(width=600, height=800).set_rotation(rotation)
        doc.save(source)
        page = doc[0]
        width, height, matrix = page.rect.width, page.rect.height, page.derotation_matrix
    item = {
        "page": 1,
        "comment": "phrase",
        "verdict": "FAIL",
        "highlight_quads": [[0.1, 0.2, 0.6, 0.22]],
    }
    (annotation,) = feedback_items_to_annotations([item], [(width, height)], grader_name="AI")
    to_pdf_space(annotation, width, height, rotation, matrix)
    with PDFAnnotator(source) as annotator:
        assert annotator.add_annotations([annotation]) == 1
        if edit:
            (shown,) = annotator.get_annotations_on_page(0)
            assert annotator.update_annotation(str(shown["xref"]), new_quads=shown["quads"])
        annotator.save(target)
    with fitz.open(target) as doc:
        page = doc[0]
        (note,) = page.annots()
        corners = [fitz.Point(v) * page.rotation_matrix for v in note.vertices]
        assert len(corners) == 4
        left, top, right, bottom = 0.1 * width, 0.2 * height, 0.6 * width, 0.22 * height
        expected = [(left, top), (right, top), (left, bottom), (right, bottom)]
        assert [tuple(c) for c in corners] == [pytest.approx(e, abs=0.05) for e in expected]
