"""The listing tells when a comment was written, so that an undo can give the dates back.

Defect class: metadata loss. Undo of a delete recreates the comment from what the page holds.
The page never had the dates, so the restored comment read as written at the time of the undo.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aems_pdf_annotator import core
from aems_pdf_annotator._fitz import fitz
from aems_pdf_annotator.core import PDFAnnotator
from aems_pdf_annotator.models import AnnotationColor, AnnotationType, BBox, PDFAnnotation

CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=1)))
MODIFIED = datetime(2026, 1, 3, 3, 4, 5, tzinfo=timezone(timedelta(hours=-3, minutes=-30)))


@pytest.mark.parametrize("kind", [AnnotationType.TEXT, AnnotationType.TEXTBOX])
def test_the_listing_gives_the_dates_a_comment_was_written_with(
    tmp_path: Path, kind: AnnotationType
) -> None:
    source, target = tmp_path / "base.pdf", tmp_path / "out.pdf"
    doc = fitz.open()
    doc.new_page(width=612, height=792)
    doc.save(str(source))
    doc.close()

    with PDFAnnotator(source) as annotator:
        annotator.add_annotation(
            PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=72, y0=100, x1=272, y1=140),
                kind=kind,
                color=AnnotationColor.GREEN,
                comment="Bra.",
                grader_name="Fixture Teacher",
                created_at=CREATED,
                modified_at=MODIFIED,
            )
        )
        annotator.save(target)
    with PDFAnnotator(target) as annotator:
        (entry,) = annotator.get_annotations_on_page(0)

    assert entry["created_at"] == CREATED.isoformat()
    assert entry["modified_at"] == MODIFIED.isoformat()


@pytest.mark.parametrize(
    ("stored", "iso"),
    [
        ("D:20260102030405+01'00'", "2026-01-02T03:04:05+01:00"),
        ("D:20260102030405-03'30", "2026-01-02T03:04:05-03:30"),
        ("D:20260102030405Z", "2026-01-02T03:04:05+00:00"),
        ("D:20260102030405Z00'00'", "2026-01-02T03:04:05+00:00"),
        # Without a zone the time is not known exactly; no date is better than a wrong one.
        ("D:20260102030405", None),
        ("D:20261302030405+01'00'", None),
        ("D:20260102030405+25'00'", None),
        ("yesterday", None),
        ("", None),
        (None, None),
    ],
)
def test_a_pdf_date_is_read_as_iso_or_not_at_all(stored: str | None, iso: str | None) -> None:
    assert core._iso_from_pdf_datetime(stored) == iso
