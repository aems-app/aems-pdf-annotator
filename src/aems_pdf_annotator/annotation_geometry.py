"""Read annotation geometry without changing the PDF."""

from __future__ import annotations

import math
from typing import Any, List, Sequence

from ._fitz import fitz
from .models import AnnotationType, BBox, PDFAnnotation

_NOTE_ROOM = 18.0
_HIGHLIGHT_STRIP = 12.0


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
    # MuPDF rounds the ends by up to 1/4 of the unrotated quad height. A long
    # line as shown can be hundreds of points tall in PDF space, so tile it
    # into contiguous strips under one annotation.
    bounds = fitz.Rect(0, 0, width, height) * matrix
    strips: List[BBox] = []
    for quad in annotation.quads or [annotation.bbox]:
        rect = fitz.Rect(quad.to_rect()) * matrix
        rect.x0 = max(3, min(rect.x0, bounds.width - 4))
        rect.x1 = min(bounds.width - 3, max(rect.x1, rect.x0 + 1))
        rect.y0 = max(1, min(rect.y0, bounds.height - 2))
        rect.y1 = min(bounds.height - 1, max(rect.y1, rect.y0 + 1))
        count = math.ceil(rect.height / _HIGHLIGHT_STRIP)
        step = rect.height / count
        strips.extend(
            BBox(x0=rect.x0, y0=rect.y0 + i * step, x1=rect.x1, y1=rect.y0 + (i + 1) * step)
            for i in range(count)
        )
    annotation.quads = strips
    annotation.bbox = bounds_of(strips)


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
