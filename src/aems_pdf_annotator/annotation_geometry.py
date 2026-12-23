"""Read annotation geometry without changing the PDF."""

from __future__ import annotations

from typing import Any, List, Sequence

from ._fitz import fitz
from .models import AnnotationType, BBox, PDFAnnotation

_NOTE_ROOM = 18.0


def bounds_of(quads: Sequence[BBox]) -> BBox:
    """Return the smallest box around the given boxes."""
    return BBox(
        x0=min(q.x0 for q in quads),
        y0=min(q.y0 for q in quads),
        x1=max(q.x1 for q in quads),
        y1=max(q.y1 for q in quads),
    )


def to_pdf_space(
    annotation: PDFAnnotation, width: float, height: float, rotation: int, matrix: Any
) -> None:
    """Move a place on the page as shown to the unrotated axes ``add_annotation`` writes in.

    ``width`` and ``height`` are the page as shown, ``matrix`` its derotation matrix.
    An unturned page is left exactly as it is.
    """
    if not rotation:
        return
    if annotation.kind == AnnotationType.TEXT:
        # NoRotate notes pivot at the stored top left. Leave room on both
        # sides for the stored rectangle and the upright drawn icon.
        box = annotation.bbox
        corner: Any = fitz.Point(  # type: ignore[operator]
            min(max(box.x0, _NOTE_ROOM), width - _NOTE_ROOM),
            min(max(box.y0, _NOTE_ROOM), height - _NOTE_ROOM),
        )
        point = corner * matrix
        annotation.bbox = BBox(x0=point.x, y0=point.y, x1=point.x + 1, y1=point.y + 1)
        return
    bounds = fitz.Rect(0, 0, width, height) * matrix
    placed: List[BBox] = []
    for quad in annotation.quads or [annotation.bbox]:
        rect = fitz.Rect(quad.to_rect()) * matrix
        x0 = max(3, min(rect.x0, bounds.width - 4))
        y0 = max(1, min(rect.y0, bounds.height - 2))
        placed.append(
            BBox(
                x0=x0,
                y0=y0,
                x1=min(bounds.width - 3, max(rect.x1, x0 + 1)),
                y1=min(bounds.height - 1, max(rect.y1, y0 + 1)),
            )
        )
    annotation.quads = placed
    annotation.bbox = bounds_of(placed)


def reading_quad(page: Any, rect: Any) -> Any:
    """Return ``rect`` with its corners in the order the reader sees them.

    MuPDF rounds the ends of a highlight along the first edge of its quad. On a
    turned page the first edge of an unrotated rectangle is not the text line.
    """
    return (rect * page.rotation_matrix).quad * page.derotation_matrix


def annotation_rect(page: Any, annotation: Any, *, drawn: bool = True) -> Any:
    """Return a top-left rectangle in unrotated page coordinates.

    On turned pages, PyMuPDF 1 reports the drawn Text icon, while 2 reports
    its stored rectangle. MuPDF exposes both in rotated page coordinates.
    """
    if page.rotation not in (90, 180, 270) or annotation.type[0] != fitz.PDF_ANNOT_TEXT:  # type: ignore[attr-defined]
        return annotation.rect

    if drawn:
        rect = fitz.mupdf.pdf_bound_annot(annotation.this)
    else:
        rect = fitz.mupdf.pdf_annot_rect(annotation.this)
    return fitz.Rect(rect.x0, rect.y0, rect.x1, rect.y1) * page.derotation_matrix
