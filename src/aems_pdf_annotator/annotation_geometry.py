"""Read annotation geometry without changing the PDF."""

from __future__ import annotations

from typing import Any

from ._fitz import fitz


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
