# tests/test_core.py
import pytest
from pathlib import Path
from unittest.mock import MagicMock
from aems_pdf_annotator._fitz import fitz
from aems_pdf_annotator.core import (
    PDFAnnotator,
    _encode_subject_metadata,
    _decode_subject_metadata,
    _format_pdf_datetime,
    _infer_check_id,
    _looks_like_check_id,
    _normalize_pdf_author_name,
    _pdf_rect_to_pymupdf,
    _pymupdf_rect_to_pdf,
    ANNOTATION_TYPE_NAMES,
)
from aems_pdf_annotator.models import (
    PDFAnnotation, BBox, AnnotationColor, AnnotationType, AnnotationSource,
)


@pytest.fixture
def sample_pdf(tmp_path) -> Path:
    """Create a minimal single-page PDF for testing."""
    pdf_path = tmp_path / "test.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)  # US Letter
    page.insert_text((72, 72), "Sample exam answer text here.", fontsize=12)
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


class TestCoordinateConversion:
    def test_pymupdf_to_pdf_round_trip(self):
        page_height = 792.0
        pdf_rect = (100, 600, 200, 700)  # bottom-left origin
        pymupdf_rect = _pdf_rect_to_pymupdf(pdf_rect, page_height)
        assert pymupdf_rect[0] == 100  # x0 unchanged
        assert pymupdf_rect[2] == 200  # x1 unchanged

    def test_pdf_to_pymupdf(self):
        page_height = 792.0
        pdf_rect = (50, 100, 200, 300)
        result = _pdf_rect_to_pymupdf(pdf_rect, page_height)
        assert result == (50, 792 - 300, 200, 792 - 100)

    def test_round_trip_pymupdf_to_pdf_to_pymupdf(self):
        """Verify that converting PyMuPDF -> PDF -> PyMuPDF gives back original."""
        page_height = 792.0
        # Create a fitz.Rect to simulate PyMuPDF rect
        original = fitz.Rect(50, 100, 200, 300)
        pdf_coords = _pymupdf_rect_to_pdf(original, page_height)
        back = _pdf_rect_to_pymupdf(pdf_coords, page_height)
        assert abs(back[0] - original.x0) < 0.001
        assert abs(back[1] - original.y0) < 0.001
        assert abs(back[2] - original.x1) < 0.001
        assert abs(back[3] - original.y1) < 0.001


class TestMetadataEncoding:
    def test_encode_decode_round_trip(self):
        encoded = _encode_subject_metadata(
            "abc-123", "AI",
            check_id="Q1-1",
            original_source="AI",
            is_verdict=True,
        )
        decoded = _decode_subject_metadata(encoded)
        assert decoded["stable_id"] == "abc-123"
        assert decoded["check_id"] == "Q1-1"
        assert decoded["source"] == "AI"
        assert decoded["is_verdict"] is True

    def test_encode_drawing_metadata(self):
        encoded = _encode_subject_metadata(
            "draw-1", "HUMAN",
            drawing_style="pen",
            stroke_width=2.0,
            stroke_opacity=1.0,
            stroke_color_rgb=[255, 0, 0],
        )
        decoded = _decode_subject_metadata(encoded)
        assert decoded["drawing_style"] == "pen"
        assert decoded["stroke_width"] == 2.0
        assert decoded["stroke_color_rgb"] == [255, 0, 0]

    def test_encode_textbox_metadata(self):
        encoded = _encode_subject_metadata(
            "tb-1", "AI",
            textbox_color_rgb=[0, 128, 255],
        )
        decoded = _decode_subject_metadata(encoded)
        assert decoded["textbox_color_rgb"] == [0, 128, 255]

    def test_decode_empty_string(self):
        decoded = _decode_subject_metadata("")
        assert decoded["stable_id"] is None
        assert decoded["source"] is None

    def test_decode_plain_id(self):
        decoded = _decode_subject_metadata("some-uuid-here")
        assert decoded["stable_id"] == "some-uuid-here"
        assert decoded["source"] is None

    def test_decode_ignores_unknown_legacy_original_source_tokens(self):
        decoded = _decode_subject_metadata("legacy-id|AI|surprise|C:Q1-1")
        assert decoded["stable_id"] == "legacy-id"
        assert decoded["source"] == "AI"
        assert decoded["original_source"] is None
        assert decoded["check_id"] == "Q1-1"

    def test_uuid_like_stable_id_is_not_treated_as_check_id(self):
        stable_id = "c8e2181b-151f-4d6c-bb69-5a0aaeda6314"
        assert _looks_like_check_id(stable_id) is False
        assert _infer_check_id(stable_id, "Plain comment") is None


class TestAuthorNormalization:
    def test_strips_role_suffix(self):
        assert _normalize_pdf_author_name("Sample Teacher (Teacher)") == "Sample Teacher"

    def test_preserves_plain_name(self):
        assert _normalize_pdf_author_name("Sample Reviewer") == "Sample Reviewer"

    def test_strips_swedish_role(self):
        assert _normalize_pdf_author_name("Fixture Member (Lid)") == "Fixture Member"

    def test_empty_string(self):
        assert _normalize_pdf_author_name("") == ""

    def test_whitespace_only(self):
        assert _normalize_pdf_author_name("   ") == ""


class TestFormatPdfDatetime:
    def test_format_produces_valid_prefix(self):
        result = _format_pdf_datetime()
        assert result.startswith("D:")

    def test_format_with_utc(self):
        from datetime import datetime, timezone
        dt = datetime(2026, 3, 12, 14, 30, 0, tzinfo=timezone.utc)
        result = _format_pdf_datetime(dt)
        assert result == "D:20260312143000+00'00'"


class TestAnnotationTypeNames:
    def test_contains_common_types(self):
        assert "Highlight" in ANNOTATION_TYPE_NAMES
        assert "Text" in ANNOTATION_TYPE_NAMES
        assert "Ink" in ANNOTATION_TYPE_NAMES


class TestPDFAnnotator:
    def test_add_highlight(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            result = annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
                comment="Correct",
                grader_name="Test Grader",
            ))
            assert result is True
            output = annotator.save(sample_pdf.parent / "out.pdf")
        assert output.exists()

    def test_add_squiggly(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            result = annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=100, x1=200, y1=130),
                kind=AnnotationType.SQUIGGLY,
                color=AnnotationColor.RED,
                comment="Error",
                grader_name="Test Grader",
            ))
            assert result is True
            output = annotator.save(sample_pdf.parent / "out.pdf")
        doc = fitz.open(str(output))
        page = doc[0]
        annots = list(page.annots())
        assert len(annots) >= 1
        doc.close()

    def test_add_text_note(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            result = annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=200, x1=80, y1=230),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.AMBER,
                comment="Needs review",
                grader_name="Test Grader",
            ))
            assert result is True
            output = annotator.save(sample_pdf.parent / "out.pdf")
        assert output.exists()

    @pytest.mark.parametrize("x0_fraction", [0.95, 0.99, 0.0, 0.02])
    def test_a_text_note_icon_centre_stays_inside_the_page_bounds(self, sample_pdf, x0_fraction):
        """AEMS 2026-09-26 K=3: a note placed at x = 0.95 of the page width had its
        icon drawn from that corner, so the icon's centre (what the grading-quality
        ruler measures, required in [0.05, 0.95]) sat at ~0.965. The rendered icon's
        centre is kept inside [0.05, 0.95] of the page width, on any page size."""
        width = 612.0
        with PDFAnnotator(sample_pdf) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=x0_fraction * width, y0=200, x1=x0_fraction * width + 1, y1=201),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.RED,
                comment="Edge note",
            ))
            output = annotator.save(sample_pdf.parent / "edge.pdf")
        doc = fitz.open(str(output))
        page = doc[0]
        rect = next(iter(page.annots())).rect
        centre = (rect.x0 + rect.x1) / 2.0 / page.rect.width
        doc.close()
        assert 0.05 <= centre <= 0.95

    def test_a_note_on_a_rotated_page_is_left_as_drawn(self, tmp_path):
        """Known limitation: rotated pages are not clamped yet (see the helper's docstring)."""
        pdf_path = tmp_path / "rotated.pdf"
        doc = fitz.open()
        doc.new_page(width=612, height=792).set_rotation(90)
        doc.save(str(pdf_path))
        doc.close()
        with PDFAnnotator(pdf_path) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                # On a 90-degree page visual x = 792 - y: y = 2 is the right visual edge.
                bbox=BBox(x0=300, y0=2, x1=301, y1=3),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.RED,
                comment="Rotated note",
            ))
            output = annotator.save(tmp_path / "rotated_out.pdf")
        out = fitz.open(str(output))
        page = out[0]
        rect = next(iter(page.annots())).rect
        out.close()
        assert rect.x0 == pytest.approx(300.0)

    def test_moving_a_note_to_the_page_edge_keeps_its_centre_inside(self, sample_pdf):
        """A review-UI move sets the rect directly (Codex review): it is clamped too."""
        with PDFAnnotator(sample_pdf) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=300, y0=200, x1=301, y1=201),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.RED,
                comment="Moved note",
            ))
            page = annotator.doc[0]
            xref = next(iter(page.annots())).xref
            assert annotator.update_annotation(str(xref), new_rect=(600.0, 200.0, 616.0, 216.0))
            output = annotator.save(sample_pdf.parent / "moved.pdf")
        doc = fitz.open(str(output))
        page = doc[0]
        rect = next(iter(page.annots())).rect
        centre = (rect.x0 + rect.x1) / 2.0 / page.rect.width
        doc.close()
        assert 0.05 <= centre <= 0.95

    def test_a_highlight_is_never_moved_by_the_note_clamp(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=560, y0=60, x1=611, y1=80),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
                comment="Edge highlight",
            ))
            output = annotator.save(sample_pdf.parent / "hl.pdf")
        doc = fitz.open(str(output))
        page = doc[0]
        rect = next(iter(page.annots())).rect
        doc.close()
        assert rect.x1 > 600

    def test_a_text_note_well_inside_the_page_is_not_moved(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=300, y0=200, x1=301, y1=201),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.GREEN,
                comment="Middle note",
            ))
            output = annotator.save(sample_pdf.parent / "middle.pdf")
        doc = fitz.open(str(output))
        page = doc[0]
        rect = next(iter(page.annots())).rect
        doc.close()
        assert rect.x0 == pytest.approx(300.0)

    def test_add_drawing(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            result = annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=300, x1=200, y1=350),
                kind=AnnotationType.DRAWING,
                color=AnnotationColor.RED,
                drawing_style="pen",
                points=[[50, 300], [100, 320], [200, 350]],
                stroke_width=2.0,
                stroke_opacity=1.0,
                grader_name="Test Grader",
            ))
            assert result is True
            output = annotator.save(sample_pdf.parent / "out.pdf")
        assert output.exists()

    def test_invalid_page_index(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            result = annotator.add_annotation(PDFAnnotation(
                page_index=99,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
            ))
            assert result is False

    def test_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            PDFAnnotator(tmp_path / "nonexistent.pdf")

    def test_invalid_pdf_magic_raises_value_error(self, tmp_path):
        bad_pdf = tmp_path / "not-really-a-pdf.pdf"
        bad_pdf.write_text("plain text", encoding="utf-8")

        with pytest.raises(ValueError, match="Not a PDF file"):
            PDFAnnotator(bad_pdf)

    def test_add_annotations_batch(self, sample_pdf):
        annotations = [
            PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=50 + i * 40, x1=200, y1=80 + i * 40),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
                comment=f"Item {i}",
                grader_name="Batch Grader",
            )
            for i in range(3)
        ]
        with PDFAnnotator(sample_pdf) as annotator:
            count = annotator.add_annotations(annotations)
            assert count == 3
            output = annotator.save(sample_pdf.parent / "out.pdf")
        doc = fitz.open(str(output))
        assert len(list(doc[0].annots())) == 3
        doc.close()

    def test_context_manager_closes(self, sample_pdf):
        """Verify the context manager properly closes the document."""
        annotator = PDFAnnotator(sample_pdf)
        assert annotator.doc is not None
        annotator.close()
        assert annotator.doc is None

    def test_save_to_same_path(self, sample_pdf):
        """Verify incremental save when output_path matches pdf_path."""
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
                grader_name="Grader",
            ))
            output = annotator.save()  # Save to same path
        assert output == sample_pdf
        assert output.exists()

    def test_get_annotations_on_page(self, sample_pdf):
        """Verify reading back annotations from a page."""
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.add_annotation(PDFAnnotation(
                id="Q4-06",
                page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.HIGHLIGHT,
                color=AnnotationColor.GREEN,
                comment="Test comment",
                check_id="Q4-06",
                grader_name="Reader Grader",
            ))
            annots = annotator.get_annotations_on_page(0)
            assert len(annots) >= 1
            entry = next(annot for annot in annots if annot.get("check_id") == "Q4-06")
            assert entry["check_id"] == "Q4-06"
            assert entry["task_id"] == "Q4"

    def test_get_annotations_on_page_uses_check_id_not_uuid_prefix(self, sample_pdf):
        """Rubric IDs must survive PDF round-tripping even when stable IDs are UUIDs."""
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.add_annotation(PDFAnnotation(
                id="c8e2181b-151f-4d6c-bb69-5a0aaeda6314",
                page_index=0,
                bbox=BBox(x0=50, y0=120, x1=200, y1=150),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.GREEN,
                comment="Anchored by rubric ID",
                check_id="Q1-1",
                grader_name="Reader Grader",
            ))
            annots = annotator.get_annotations_on_page(0)
            entry = next(
                annot
                for annot in annots
                if annot.get("content", "").endswith("Anchored by rubric ID")
            )
            assert entry["check_id"] == "Q1-1"
            assert entry["task_id"] == "Q1"

    def test_update_annotation_rect_uses_top_left_coordinates(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.add_annotation(PDFAnnotation(
                id="ann-top-left",
                page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.TEXTBOX,
                color=AnnotationColor.GREEN,
                comment="Move me",
                grader_name="Reader Grader",
                stroke_color_rgb=[0, 0, 0],
            ))

            updated = annotator.update_annotation(
                "ann-top-left",
                new_rect=(60, 60, 210, 90),
            )

            assert updated[0] is True  # FreeText recreation reports its replacement xref.
            page = annotator.doc[0]
            moved = next(page.annots())
            assert updated[1:] == (0, moved.xref)
            assert moved.rect.x0 == pytest.approx(60, abs=0.5)
            assert moved.rect.y0 == pytest.approx(60, abs=0.5)

    def test_update_annotation_rect_transfers_ai_ownership_to_human(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.add_annotation(PDFAnnotation(
                id="ann-ai-move",
                page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=AnnotationType.TEXTBOX,
                color=AnnotationColor.GREEN,
                comment="Move me",
                grader_name="AI",
                source=AnnotationSource.AI,
                original_source=AnnotationSource.AI,
            ))

            updated = annotator.update_annotation(
                "ann-ai-move",
                new_rect=(60, 60, 210, 90),
                grader_name="Reader Grader",
            )

            assert updated[0] is True
            ann = annotator.get_annotations_on_page(0)[0]
            assert ann["source"] == "HUMAN"
            assert ann["original_source"] == "AI"
            # AI markers stay authored by AEMS after a teacher edit (MASTER 502).
            assert ann["grader_name"] == "AEMS"

    @pytest.mark.parametrize("kind,cross_page,explicit_source,move", [
        (AnnotationType.TEXT, False, False, True),
        (AnnotationType.TEXT, False, True, True),
        (AnnotationType.TEXT, True, False, True),
        (AnnotationType.TEXT, True, True, True),
        (AnnotationType.HIGHLIGHT, False, False, True),
        (AnnotationType.HIGHLIGHT, False, True, True),
        (AnnotationType.HIGHLIGHT, False, True, False),
        (AnnotationType.TEXT, False, False, False),
    ])
    def test_ownership_move_roundtrip_preserves_ai_author(
        self, sample_pdf, tmp_path, kind, cross_page, explicit_source, move,
    ):
        with PDFAnnotator(sample_pdf) as annotator:
            annotator.doc.new_page(width=612, height=792)
            annotator.add_annotation(PDFAnnotation(
                id="ownership-roundtrip", page_index=0,
                bbox=BBox(x0=50, y0=50, x1=200, y1=80),
                kind=kind, color=AnnotationColor.GREEN,
                comment="Teacher feedback", grader_name="Fixture Teacher",
                source=AnnotationSource.AI,
            ))
            page = annotator.doc[0]
            pdf_annotation = next(page.annots())
            original_author = pdf_annotation.info["title"]
            assert original_author == "AEMS"  # AI-created: never the grading account's name
            old_rect = tuple(pdf_annotation.rect)
            kwargs = {}
            if move:
                kwargs["new_rect"] = tuple(value + 10 for value in old_rect)
            elif not explicit_source:
                kwargs["new_rect"] = old_rect
            if cross_page:
                kwargs["new_page_index"] = 1
            if explicit_source:
                kwargs["new_source"] = "HUMAN"
            result = annotator.update_annotation("ownership-roundtrip", **kwargs)
            assert result[0] if isinstance(result, tuple) else result
            output = tmp_path / "ownership-roundtrip.pdf"
            annotator.doc.save(str(output))

        with PDFAnnotator(output) as reopened:
            target_page = 1 if cross_page else 0
            entry = reopened.get_annotations_on_page(target_page)[0]
            expected_source = "HUMAN" if move or explicit_source else "AI"
            assert entry["source"] == expected_source
            if expected_source == "HUMAN":
                assert entry["original_source"] == "AI"
            assert entry["grader_name"] == original_author
            page = reopened.doc[target_page]
            assert next(page.annots()).info["title"] == original_author

    def test_delete_annotation_refreshes_by_xref_with_load_annot(self, sample_pdf):
        """Deletion should reload by xref directly instead of scanning all annotations."""
        with PDFAnnotator(sample_pdf) as annotator:
            page = MagicMock()
            loaded_annot = MagicMock()
            loaded_annot.xref = 321
            stale_annot = MagicMock()
            stale_annot.xref = 321
            annotator.doc = MagicMock()
            annotator.doc.__getitem__.return_value = page
            page.load_annot.return_value = loaded_annot
            annotator._find_annotation = MagicMock(return_value=(0, stale_annot))

            assert annotator.delete_annotation("321") is True
            page.load_annot.assert_called_once_with(321)
            page.delete_annot.assert_called_once_with(loaded_annot)

    def test_find_annotation_by_id_does_not_suffix_match_colon_ids(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            page = MagicMock()
            annot = MagicMock()
            annot.info = {"subject": "uuid:1"}
            annot.xref = None
            page.annots.return_value = [annot]
            annotator.doc = MagicMock()
            annotator.doc.page_count = 1
            annotator.doc.__getitem__.return_value = page

            assert annotator.find_annotation_by_id("1") is None

    def test_extract_ink_points_skips_malformed_points(self, sample_pdf):
        with PDFAnnotator(sample_pdf) as annotator:
            annot = MagicMock()
            valid_point = MagicMock()
            valid_point.x = 10
            valid_point.y = 20
            annot.vertices = [[valid_point, object(), (30, 40)]]

            page = annotator.doc.new_page(width=100, height=100)
            points = annotator._extract_ink_points_pdf(annot, page)

            assert points == [[10.0, 80.0], [30.0, 60.0]]

def _raw_note_rect(path: Path) -> tuple[float, float, float, float]:
    """The note's /Rect as stored (viewers draw this; PyMuPDF reports a fixed 16 pt)."""
    doc = fitz.open(str(path))
    page = doc[0]  # the page must outlive its annotation (PyMuPDF)
    annot = next(iter(page.annots()))
    raw = doc.xref_get_key(annot.xref, "Rect")[1].strip("[]").split()
    doc.close()
    return tuple(float(value) for value in raw)


@pytest.fixture
def photo_page_pdf(tmp_path) -> Path:
    """A phone-photo page: 2566 x 3919 pt, as AEMS receives from phone uploads."""
    pdf_path = tmp_path / "photo.pdf"
    doc = fitz.open()
    doc.new_page(width=2566, height=3919)
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


class TestNoteIconScale:
    """AEMS 2026-10-04: on a 2566 pt phone-photo page the fixed 16 pt note icon was a 4 px dot
    in Chrome's PDF viewer at fit-to-page; on a scanned A4 it is ~2.2% of the page width."""

    def _add_note(self, path: Path, x0: float, y0: float) -> Path:
        with PDFAnnotator(path) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=x0, y0=y0, x1=x0 + 1, y1=y0 + 1),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.GREEN,
                comment="Note",
            ))
            return annotator.save(path.parent / "noted.pdf")

    def test_a_note_on_a_photo_page_is_drawn_in_proportion_to_the_page(self, photo_page_pdf):
        output = self._add_note(photo_page_pdf, 1000.0, 1200.0)
        x0, y0, x1, y1 = _raw_note_rect(output)
        assert (x1 - x0) == pytest.approx(16.0 * 2566 / 720, abs=0.5)
        assert (y1 - y0) == pytest.approx(x1 - x0, abs=0.01)
        doc = fitz.open(str(output))
        page = doc[0]
        reported = next(iter(page.annots())).rect
        doc.close()
        # The anchor (top-left, what the grading ruler measures) does not move.
        assert reported.x0 == pytest.approx(1000.0, abs=0.5)
        assert reported.y0 == pytest.approx(1200.0, abs=0.5)

    def test_a_note_on_a_letter_page_keeps_the_native_size(self, sample_pdf):
        x0, _, x1, _ = _raw_note_rect(self._add_note(sample_pdf, 100.0, 200.0))
        assert (x1 - x0) == pytest.approx(16.0, abs=0.5)

    def test_a_scaled_icon_stays_on_the_page_at_the_bottom_right(self, photo_page_pdf):
        x0, y0, x1, y1 = _raw_note_rect(self._add_note(photo_page_pdf, 2560.0, 3915.0))
        assert x1 <= 2566.0 + 0.01 and y0 >= -0.01

    def test_a_moved_note_keeps_its_scaled_size(self, photo_page_pdf):
        with PDFAnnotator(photo_page_pdf) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=500, y0=500, x1=501, y1=501),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.RED,
                comment="Moved",
            ))
            page = annotator.doc[0]
            xref = next(iter(page.annots())).xref
            assert annotator.update_annotation(str(xref), new_rect=(800.0, 900.0, 816.0, 916.0))
            output = annotator.save(photo_page_pdf.parent / "moved_photo.pdf")
        x0, _, x1, _ = _raw_note_rect(output)
        assert (x1 - x0) == pytest.approx(16.0 * 2566 / 720, abs=0.5)

    def test_a_note_on_a_standard_page_is_left_exactly_as_placed(self, tmp_path):
        """AEMS full suite 2026-10-04: on an A4 page the save-time pass rewrote a note that a
        caller had sized itself, shrinking it and moving its anchor by 0.005 pt (two-decimal
        /Rect). Pages up to the reference width are never touched."""
        pdf_path = tmp_path / "a4.pdf"
        doc = fitz.open()
        doc.new_page(width=595, height=842)
        doc.save(str(pdf_path))
        doc.close()
        x0, y0 = 0.845 * 595, 0.761 * 842
        with PDFAnnotator(pdf_path) as annotator:
            assert annotator.add_annotation(PDFAnnotation(
                page_index=0,
                bbox=BBox(x0=x0, y0=y0, x1=x0 + 1, y1=y0 + 1),
                kind=AnnotationType.TEXT,
                color=AnnotationColor.RED,
                comment="Sized by the caller",
            ))
            page = annotator.doc[0]
            note = next(iter(page.annots()))
            note.set_rect(fitz.Rect(x0, y0, x0 + 20, y0 + 20))
            output = annotator.save(tmp_path / "a4_out.pdf")
        rx0, ry0, rx1, ry1 = _raw_note_rect(output)
        assert rx1 - rx0 == pytest.approx(20.0, abs=1e-3)
        assert rx0 == pytest.approx(x0, abs=1e-4)
        assert ry1 == pytest.approx(842 - y0, abs=1e-4)

    def test_a_scaled_note_keeps_its_anchor_to_a_ten_thousandth_of_a_point(self, photo_page_pdf):
        x0, y0 = 1234.5678, 2345.6789
        output = self._add_note(photo_page_pdf, x0, y0)
        rx0, _, _, ry1 = _raw_note_rect(output)
        assert rx0 == pytest.approx(x0, abs=1e-3)
        assert ry1 == pytest.approx(3919 - y0, abs=1e-3)
