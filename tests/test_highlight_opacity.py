"""A highlight asked to be translucent is stored so, and stays so when the comment is edited.

On a photographed page the writing is thin pencil: under a solid fill it cannot be read.
"""

from pathlib import Path
from typing import Any, Optional

import pytest

from aems_pdf_annotator import PDFAnnotator
from aems_pdf_annotator._fitz import fitz
from aems_pdf_annotator.models import (
    AnnotationColor,
    AnnotationType,
    BBox,
    PDFAnnotation,
)

LIGHT = 0.35
LINE = BBox(x0=60, y0=100, x1=260, y1=130)


def _booklet(tmp_path: Path, **fields: Any) -> Path:
    path = tmp_path / "booklet.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.new_page()
        doc.save(path)
    with PDFAnnotator(path) as annotator:
        assert annotator.add_annotation(
            PDFAnnotation(
                id="mark",
                page_index=0,
                bbox=LINE,
                quads=[LINE],
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.RED,
                comment="Fel tecken.",
                **fields,
            )
        )
        annotator.save(path)
    return path


def _strength(path: Path, page_index: int = 0) -> Optional[float]:
    """The /CA of the only comment on the page, None when it is solid."""
    with fitz.open(path) as doc:
        page = doc[page_index]
        (annot,) = page.annots()
        kind, value = doc.xref_get_key(annot.xref, "CA")
        return None if kind == "null" else pytest.approx(float(value), abs=1e-3)


def _paint(path: Path) -> tuple:
    with fitz.open(path) as doc:
        return doc[0].get_pixmap().pixel(160, 115)


def test_a_light_highlight_is_painted_light_in_the_same_colour(tmp_path: Path) -> None:
    path = _booklet(tmp_path, opacity=LIGHT)
    assert _strength(path) == LIGHT
    red, green, blue = _paint(path)
    assert red > 250 and 150 < green < 185 and 150 < blue < 185
    with fitz.open(path) as doc:
        page = doc[0]
        (annot,) = page.annots()
        assert annot.colors["stroke"] == pytest.approx((1.0, 0.0, 0.0))


@pytest.mark.parametrize("fields", [{}, {"opacity": None}, {"opacity": 1.0}])
def test_a_highlight_is_solid_unless_asked(tmp_path: Path, fields: dict) -> None:
    """The model's default (0.7) is for note icons and never reached a highlight."""
    path = _booklet(tmp_path, **fields)
    assert _strength(path) is None
    assert _paint(path) == (255, 0, 0)


@pytest.mark.parametrize(
    "edit",
    [
        {"new_content": "Rätt."},
        {"new_color": "green"},
        {"new_quads": [[60, 100, 200, 130]]},
        {"new_quads": [[60, 100, 200, 130]], "new_color": "green"},
        {"new_anchor_text": "ord"},
        {"new_rect": (70, 200, 270, 230)},
        {"new_page_index": 1, "new_rect": (60, 100, 260, 130)},
    ],
    ids=lambda edit: "+".join(edit),
)
@pytest.mark.parametrize("strength", [LIGHT, None])
def test_an_edit_keeps_the_strength(
    tmp_path: Path, edit: dict, strength: Optional[float]
) -> None:
    path = _booklet(tmp_path, **({} if strength is None else {"opacity": strength}))
    with PDFAnnotator(path) as annotator:
        done = annotator.update_annotation("mark", **edit)
        assert done[0] if isinstance(done, tuple) else done
        annotator.save(path)
    assert _strength(path, edit.get("new_page_index", 0)) == strength


def test_the_listing_tells_a_light_highlight_only(tmp_path: Path) -> None:
    """The undo of a delete creates the comment again from the listing."""
    path = _booklet(tmp_path, opacity=LIGHT)
    with PDFAnnotator(path) as annotator:
        (light,) = annotator.get_annotations_on_page(0)
    assert light["opacity"] == pytest.approx(LIGHT)
    with PDFAnnotator(_booklet(tmp_path)) as annotator:
        (solid,) = annotator.get_annotations_on_page(0)
    assert "opacity" not in solid
